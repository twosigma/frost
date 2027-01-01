// SPDX-License-Identifier: GPL-2.0-only OR BSD-2-Clause
/*
 * FROST memory error unit driver
 *
 * Copyright 2026 Two Sigma Open Source, LLC
 *
 * The unit (hw/rtl/cpu_and_mem/memory_error_unit.sv in the FROST tree)
 * counts the DDR controller's corrected (CE) and uncorrectable (UE) ECC
 * errors, which a board-specific reader polls from the controller, and the
 * error responses DDR returns to the cache hierarchy. It keeps the physical
 * address of the latest ECC report of each kind and raises one level
 * interrupt for the kinds enabled in IRQ_EN.
 *
 * The driver samples new addresses before clearing the observed status bits,
 * logs the reports and exposes counters as read-only sysfs attributes.
 * Observed CE addresses queue atomic line scrubs in process context, with
 * explicit writeback when Zicbom is available. A background
 * patrol reads RAM to find errors in idle data. A failed fill raises a
 * precise load access fault (cause 5) for a CPU load or a store/AMO access
 * fault for the scrub AMO. The scrub and patrol paths recover locally from
 * synchronous faults. A fatal dirty writeback can stop the hart before
 * software can respond.
 *
 * An error response interrupts before the load that caused it takes its fault.
 * The handler masks the kinds a failing access raises, so that the load can
 * reach the fault.
 *
 * Registers are 32 bits, read with readl() and written with writel() at
 * 4-aligned offsets; the two 64-bit address registers are read with readq().
 * The register bus writes only the upper register of a 64-bit store's dword.
 */

#include <linux/atomic.h>
#include <linux/bitfield.h>
#include <linux/bits.h>
#include <linux/debugfs.h>
#include <linux/device.h>
#include <linux/interrupt.h>
#include <linux/io.h>
#include <linux/ioport.h>
#include <linux/jiffies.h>
#include <linux/kfifo.h>
#include <linux/limits.h>
#include <linux/math64.h>
#include <linux/mm.h>
#include <linux/mmzone.h>
#include <linux/mod_devicetable.h>
#include <linux/module.h>
#include <linux/platform_device.h>
#include <linux/seq_file.h>
#include <linux/uaccess.h>
#include <linux/vmalloc.h>
#include <linux/workqueue.h>

#ifdef CONFIG_RISCV
#include <asm/asm-extable.h>
#include <asm/cacheflush.h>
#include <asm/cpufeature.h>
#include <asm/insn-def.h>
#endif

#define MEMERR_CAPS 0x00
#define MEMERR_STATUS 0x04
#define MEMERR_IRQ_EN 0x08
#define MEMERR_CE_COUNT 0x10
#define MEMERR_UE_COUNT 0x14
#define MEMERR_AXI_RD_ERRS 0x18
#define MEMERR_AXI_WR_ERRS 0x1c
#define MEMERR_CE_ADDR 0x20
#define MEMERR_UE_ADDR 0x28
#define MEMERR_AXI_ERR 0x30
#define MEMERR_ECC_POLLS 0x38

#define MEMERR_CAPS_ECC BIT(0)
#define MEMERR_CAPS_VERSION GENMASK(15, 8)

/* STATUS and IRQ_EN */
#define MEMERR_CE BIT(0)
#define MEMERR_UE BIT(1)
#define MEMERR_AXI_RD BIT(2)
#define MEMERR_AXI_WR BIT(3)
#define MEMERR_CE_ADDR_NEW BIT(4)
#define MEMERR_UE_ADDR_NEW BIT(5)
#define MEMERR_ALL GENMASK(5, 0)
/*
 * What an access can raise on the way to its own fault. Corrected errors
 * are left out: they let the access complete.
 */
#define MEMERR_FAULT (MEMERR_UE | MEMERR_AXI_RD | MEMERR_AXI_WR | MEMERR_UE_ADDR_NEW)
#define MEMERR_UNMASK_MS 10

/* AXI_ERR */
#define MEMERR_AXI_ERR_WRITE BIT(0)
#define MEMERR_AXI_ERR_RESP GENMASK(2, 1)
#define MEMERR_AXI_ERR_ID GENMASK(15, 8)

#define MEMERR_LINE_BYTES 64
#define MEMERR_PATROL_BATCH_MAX 4096

static unsigned int patrol_seconds = 86400;
module_param(patrol_seconds, uint, 0444);
MODULE_PARM_DESC(patrol_seconds, "Seconds per RAM patrol pass (0 disables patrol)");

struct frost_memerr {
	struct device *dev;
	void __iomem *base;
	phys_addr_t reg_addr;
	int irq;
	struct dentry *debugfs;
	struct work_struct scrub_work;
	DECLARE_KFIFO(scrub_queue, u64, 64);
	spinlock_t scrub_lock;
	atomic64_t scrubbed_lines;
	atomic64_t scrub_skipped;
	atomic64_t patrol_lines;
	atomic64_t patrol_passes;
	struct delayed_work patrol_work;
	struct delayed_work unmask_work;
	u64 ram_lines;
	u64 patrol_cursor;
	u64 patrol_visited;
	u64 patrol_start;
	unsigned int patrol_batch;
	/* Last counter samples, updated even when a log message is suppressed. */
	u32 ce_logged;
	u32 rd_logged;
	u32 wr_logged;
	/* Changed CE readback awaiting the next CE address sample. */
	u64 deferred_ce;
	bool deferred_ce_valid;
};

static u32 memerr_read(struct frost_memerr *me, unsigned int offset)
{
	return readl(me->base + offset);
}

struct memerr_ram_check {
	u64 addr;
	bool found;
};

static int memerr_check_ram(struct resource *res, void *arg)
{
	struct memerr_ram_check *check = arg;

	check->found = res->start <= check->addr &&
		res->end >= check->addr + MEMERR_LINE_BYTES - 1;
	return check->found;
}

static int memerr_scrub_word(u64 *word)
{
#if defined(CONFIG_RISCV) && defined(CONFIG_64BIT) && defined(CONFIG_MMU)
	int err = 0;

	/*
	 * Keep the add-zero atomic against CPU and DMA writers. A prior load
	 * cannot protect a later AMO fill. If the AMO faults, the exception
	 * table resumes at label 3 and returns -EFAULT.
	 */
	asm volatile("1:\tamoadd.d zero, zero, %[word]\n"
		     "\tj 2f\n"
		     "3:\tli %[err], %[efault]\n"
		     "2:\n"
		     _ASM_EXTABLE(1b, 3b)
		     : [err] "+r" (err), [word] "+A" (*word)
		     : [efault] "i" (-EFAULT)
		     : "memory");
	return err;
#else
	return -EOPNOTSUPP;
#endif
}

#if defined(CONFIG_RISCV) && defined(CONFIG_64BIT) && defined(CONFIG_MMU)
static int memerr_clean_block(void *addr)
{
	register void *a0 asm("a0") = addr;
	int err = 0;

	/* Recover synchronous faults at the CBO just as for the scrub AMO. */
	asm volatile("1:\n\t" CBO_CLEAN(a0)
		     "\tj 2f\n"
		     "3:\tli %[err], %[efault]\n"
		     "2:\n"
		     _ASM_EXTABLE(1b, 3b)
		     : [err] "+&r" (err)
		     : "r" (a0), [efault] "i" (-EFAULT)
		     : "memory");
	return err;
}
#endif

static int memerr_clean_line(void *line)
{
#if defined(CONFIG_RISCV) && defined(CONFIG_64BIT) && defined(CONFIG_MMU)
	unsigned int step, off;
	int err;

	if (!IS_ENABLED(CONFIG_RISCV_ISA_ZICBOM) ||
	    !riscv_isa_extension_available(NULL, ZICBOM))
		return 0;
	step = riscv_cbom_block_size;
	if (!step)
		return 0;

	/* Push the corrected data through both caches for fresh DDR ECC. */
	for (off = 0; off < MEMERR_LINE_BYTES; off += step) {
		err = memerr_clean_block((u8 *)line + off);
		if (err)
			return err;
	}
	/* Order the cache cleans before unmapping the page and counting the scrub. */
	mb();
#endif
	return 0;
}

static int frost_memerr_scrub_line(struct frost_memerr *me, u64 addr)
{
	struct memerr_ram_check check = {
		.addr = round_down(addr, MEMERR_LINE_BYTES),
	};
	struct page *page;
	u64 *words;
	void *mapping;
	int err = -ENXIO;
	int i;

	/* A valid PFN alone can include holes in a sparse memory section. */
	walk_iomem_res_desc(IORES_DESC_NONE, IORESOURCE_SYSTEM_RAM | IORESOURCE_BUSY,
			    check.addr, check.addr + MEMERR_LINE_BYTES - 1,
			    &check, memerr_check_ram);
	if (!check.found)
		goto skipped;
	page = pfn_to_online_page(PHYS_PFN(check.addr));
	if (!page)
		goto skipped;

	/* Text and rodata can have read-only aliases in the linear map. */
	mapping = vmap(&page, 1, VM_MAP, PAGE_KERNEL);
	if (!mapping) {
		err = -ENOMEM;
		goto skipped;
	}
	words = mapping + offset_in_page(check.addr);
	for (i = 0; i < MEMERR_LINE_BYTES / sizeof(*words); i++) {
		err = memerr_scrub_word(&words[i]);
		if (err)
			break;
	}
	if (!err)
		err = memerr_clean_line(words);
	vunmap(mapping);
	if (err) {
		dev_err_ratelimited(me->dev, "scrub failed at line %#llx (%d)\n",
				    check.addr, err);
		goto skipped;
	}
	atomic64_inc(&me->scrubbed_lines);
	return 0;

skipped:
	atomic64_inc(&me->scrub_skipped);
	return err;
}

static void frost_memerr_scrub_work(struct work_struct *work)
{
	struct frost_memerr *me = container_of(work, struct frost_memerr, scrub_work);
	u64 addr;

	while (kfifo_out_spinlocked(&me->scrub_queue, &addr, 1, &me->scrub_lock)) {
		frost_memerr_scrub_line(me, addr);
		cond_resched();
	}
}

static void frost_memerr_queue_scrub(struct frost_memerr *me, u64 addr)
{
	if (!kfifo_in_spinlocked(&me->scrub_queue, &addr, 1, &me->scrub_lock)) {
		atomic64_inc(&me->scrub_skipped);
		return;
	}
	schedule_work(&me->scrub_work);
}

static int memerr_count_ram(struct resource *res, void *arg)
{
	struct frost_memerr *me = arg;
	u64 start = ALIGN(res->start, MEMERR_LINE_BYTES);
	u64 end = round_down(res->end + 1, MEMERR_LINE_BYTES);

	if (end > start)
		me->ram_lines += (end - start) / MEMERR_LINE_BYTES;
	return 0;
}

struct memerr_patrol {
	struct frost_memerr *me;
	unsigned int left;
	unsigned int read;
	unsigned long deadline;
};

static int memerr_read_ram(struct resource *res, void *arg)
{
	struct memerr_patrol *patrol = arg;
	struct frost_memerr *me = patrol->me;
	u64 addr = ALIGN(res->start, MEMERR_LINE_BYTES);
	u64 end = round_down(res->end + 1, MEMERR_LINE_BYTES);
	u64 word;

	while (addr < end) {
		u64 page_end = min(end, (addr | (PAGE_SIZE - 1)) + 1);
		bool online = pfn_to_online_page(PHYS_PFN(addr));

		/* The nofault read also tolerates pages absent from the linear map. */
		do {
			if (online && !copy_from_kernel_nofault(&word, __va(addr),
							      sizeof(word)))
				patrol->read++;
			addr += MEMERR_LINE_BYTES;
			me->patrol_cursor = addr;
			me->patrol_visited++;
			patrol->left--;
		} while (addr < page_end && patrol->left);
		cond_resched();
		if (!patrol->left || time_after_eq(jiffies, patrol->deadline))
			return 1;
	}
	return 0;
}

static void frost_memerr_patrol_work(struct work_struct *work)
{
	struct frost_memerr *me = container_of(to_delayed_work(work),
					     struct frost_memerr, patrol_work);
	struct memerr_patrol patrol = {
		.me = me,
		.left = me->patrol_batch,
		.deadline = jiffies + msecs_to_jiffies(2),
	};
	u64 period = (u64)patrol_seconds * HZ;
	u64 now, due, delay;
	int ret;

	ret = walk_iomem_res_desc(IORES_DESC_NONE,
				 IORESOURCE_SYSTEM_RAM | IORESOURCE_BUSY,
				 me->patrol_cursor, U64_MAX, &patrol, memerr_read_ram);
	atomic64_add(patrol.read, &me->patrol_lines);
	now = get_jiffies_64();
	/* -EINVAL also means there is no RAM left after the last batch. */
	if (ret <= 0) {
		atomic64_inc(&me->patrol_passes);
		me->patrol_cursor = 0;
		me->patrol_visited = 0;
		me->patrol_start = max(me->patrol_start + period, now);
	}
	/* Pace by the pass's start, so time spent reading does not add drift. */
	due = me->patrol_start + mul_u64_u64_div_u64(me->patrol_visited,
						   period, me->ram_lines);
	delay = due > now ? min_t(u64, due - now, MAX_JIFFY_OFFSET) : 1;
	schedule_delayed_work(&me->patrol_work, delay);
}

static int memerr_scrub_set(void *data, u64 addr)
{
	return frost_memerr_scrub_line(data, addr);
}
DEFINE_DEBUGFS_ATTRIBUTE(memerr_scrub_fops, NULL, memerr_scrub_set, "%llu\n");

static int memerr_selftest_show(struct seq_file *s, void *unused)
{
	struct frost_memerr *me = s->private;
	struct page *page;
	u64 *words;
	unsigned int i;
	bool pass = false;

	page = alloc_page(GFP_KERNEL);
	if (!page)
		goto result;
	words = page_address(page);
	for (i = 0; i < PAGE_SIZE / sizeof(*words); i++)
		words[i] = 0x5a39c6e187d24bf0ULL ^ i;
	for (i = 0; i < PAGE_SIZE; i += MEMERR_LINE_BYTES) {
		if (frost_memerr_scrub_line(me, page_to_phys(page) + i))
			goto free;
		cond_resched();
	}
	for (i = 0; i < PAGE_SIZE / sizeof(*words); i++) {
		if (READ_ONCE(words[i]) != (0x5a39c6e187d24bf0ULL ^ i))
			goto free;
	}
	pass = frost_memerr_scrub_line(me, me->reg_addr) == -ENXIO;
free:
	__free_page(page);
result:
	seq_printf(s, "FROST_MEMERR_SELFTEST_%s\n", pass ? "PASS" : "FAIL");
	return 0;
}
DEFINE_SHOW_ATTRIBUTE(memerr_selftest);

struct memerr_addresses {
	u64 ce;
	u64 ue;
};

struct memerr_snapshot {
	struct memerr_addresses before;
	struct memerr_addresses after;
	u32 status;
	u32 pending;
	u32 ce;
	u32 ue;
	u32 rd;
	u32 wr;
	u32 axi;
};

static void memerr_read_addresses(struct frost_memerr *me, u32 status,
				  struct memerr_addresses *addr)
{
	if (status & MEMERR_CE_ADDR_NEW)
		addr->ce = readq(me->base + MEMERR_CE_ADDR);
	if (status & MEMERR_UE_ADDR_NEW)
		addr->ue = readq(me->base + MEMERR_UE_ADDR);
}

static void memerr_report_ce(struct frost_memerr *me, u64 addr)
{
	dev_warn_ratelimited(me->dev, "corrected memory error captured at %#llx\n", addr);
	frost_memerr_queue_scrub(me, addr);
}

static void memerr_report_addresses(struct frost_memerr *me, u32 status,
				    const struct memerr_addresses *addr)
{
	if (status & MEMERR_CE_ADDR_NEW)
		memerr_report_ce(me, addr->ce);
	if (status & MEMERR_UE_ADDR_NEW)
		dev_crit_ratelimited(me->dev, "uncorrectable memory error captured at %#llx\n",
				     addr->ue);
}

static void memerr_log_axi(struct frost_memerr *me, const char *channel,
			    u32 count, u32 previous, bool reported)
{
	if (count != previous)
		dev_err_ratelimited(me->dev, "%s%u DDR %s error responses (%u so far%s)\n",
				    count == U32_MAX ? "at least " : "", count - previous,
				    channel, count, count == U32_MAX ? ", saturated" : "");
	else if (reported && count == U32_MAX)
		dev_err_ratelimited(me->dev, "DDR %s error response (counter saturated)\n",
				    channel);
}

static void frost_memerr_log(struct frost_memerr *me, const struct memerr_snapshot *s,
			     bool probe)
{
	bool missing = (s->status & MEMERR_UE) && !(s->status & MEMERR_UE_ADDR_NEW);
	u32 replaced = 0;

	if ((s->status & MEMERR_UE) || (probe && s->ue))
		dev_crit_ratelimited(me->dev, "uncorrectable memory error%s (%u so far%s)\n",
				     missing ? ", address not captured" : "",
				     s->ue, s->ue == U32_MAX ? ", saturated" : "");
	if (s->ce != me->ce_logged)
		dev_warn_ratelimited(me->dev, "%s%u corrected memory errors (%u so far%s)\n",
				     s->ce == U32_MAX ? "at least " : "", s->ce - me->ce_logged,
				     s->ce, s->ce == U32_MAX ? ", saturated" : "");
	else if ((s->status & MEMERR_CE) && s->ce == U32_MAX)
		dev_warn_ratelimited(me->dev, "corrected memory error (counter saturated)\n");

	if (s->after.ce != s->before.ce)
		replaced |= MEMERR_CE_ADDR_NEW;
	if (s->after.ue != s->before.ue)
		replaced |= MEMERR_UE_ADDR_NEW;

	/*
	 * A pending bit can belong to a later capture than the readback.
	 * Keep a changed CE until the next sample. If it matches, that
	 * sample reports it once. Otherwise report the displaced line first.
	 */
	if (s->status & MEMERR_CE_ADDR_NEW) {
		if (me->deferred_ce_valid && me->deferred_ce != s->before.ce)
			memerr_report_ce(me, me->deferred_ce);
		me->deferred_ce_valid = replaced & s->pending & MEMERR_CE_ADDR_NEW;
		me->deferred_ce = s->after.ce;
	}
	memerr_report_addresses(me, s->status, &s->before);
	memerr_report_addresses(me, replaced & ~s->pending, &s->after);

	memerr_log_axi(me, "read", s->rd, me->rd_logged, s->status & MEMERR_AXI_RD);
	memerr_log_axi(me, "write", s->wr, me->wr_logged, s->status & MEMERR_AXI_WR);
	if (s->rd != me->rd_logged || s->wr != me->wr_logged ||
	    (s->status & (MEMERR_AXI_RD | MEMERR_AXI_WR)))
		dev_err_ratelimited(me->dev,
				    "latest AXI error (independent sample): %s, response %lu, id %lu\n",
				    (s->axi & MEMERR_AXI_ERR_WRITE) ? "write" : "read",
				    FIELD_GET(MEMERR_AXI_ERR_RESP, s->axi),
				    FIELD_GET(MEMERR_AXI_ERR_ID, s->axi));
	me->ce_logged = s->ce;
	me->rd_logged = s->rd;
	me->wr_logged = s->wr;
}

static void frost_memerr_drain(struct frost_memerr *me, u32 status, bool probe)
{
	struct memerr_snapshot s = { .status = status };

	/*
	 * Each address register holds only the latest capture. Read it on
	 * both sides of W1C, then check STATUS *after* the second read.
	 * A changed address with a clear bit was overwritten before W1C.
	 * Leave set bits for the next interrupt, even for the same address.
	 * A changed CE readback may need a separate scrub at that point.
	 */
	if (s.status) {
		memerr_read_addresses(me, s.status, &s.before);
		writel(s.status, me->base + MEMERR_STATUS);
		memerr_read_addresses(me, s.status, &s.after);
		s.pending = memerr_read(me, MEMERR_STATUS);
	}

	/*
	 * Include increments up to the clear. Later ones can already be
	 * visible too, so track deltas independently of addresses and IDs.
	 * Probe also picks up counts left by an earlier driver instance.
	 */
	s.ce = memerr_read(me, MEMERR_CE_COUNT);
	s.ue = memerr_read(me, MEMERR_UE_COUNT);
	s.rd = memerr_read(me, MEMERR_AXI_RD_ERRS);
	s.wr = memerr_read(me, MEMERR_AXI_WR_ERRS);
	s.axi = memerr_read(me, MEMERR_AXI_ERR);
	frost_memerr_log(me, &s, probe);
}

static void frost_memerr_unmask_work(struct work_struct *work)
{
	struct frost_memerr *me = container_of(to_delayed_work(work),
					     struct frost_memerr, unmask_work);

	/* A kind that arrived while masked is still in STATUS and interrupts now. */
	writel(MEMERR_ALL, me->base + MEMERR_IRQ_EN);
}

/*
 * The unit sees an error response before the load that caused it does, and the
 * hart takes a pending interrupt before the load's own fault. The load then
 * starts again and fails again. Were that to interrupt as well, it would never
 * reach its fault, so mask the kinds it raises before clearing them and let
 * delayed work enable them again.
 *
 * Handle only enabled kinds. IRQ_EN then has one writer at a time, even with
 * the work on another CPU: the handler while MEMERR_FAULT is enabled, and the
 * work it queues while it is masked. A masked kind stays pending.
 */
static irqreturn_t frost_memerr_irq(int irq, void *data)
{
	struct frost_memerr *me = data;
	u32 status = memerr_read(me, MEMERR_STATUS);

	status &= memerr_read(me, MEMERR_IRQ_EN);
	if (!status)
		return IRQ_NONE;
	if (status & MEMERR_FAULT)
		writel(MEMERR_ALL & ~MEMERR_FAULT, me->base + MEMERR_IRQ_EN);
	frost_memerr_drain(me, status, false);
	/* Start the delay here, as a slow console can take longer to log. */
	if (status & MEMERR_FAULT)
		schedule_delayed_work(&me->unmask_work, msecs_to_jiffies(MEMERR_UNMASK_MS));
	return IRQ_HANDLED;
}

static ssize_t memerr_show32(struct device *dev, char *buf, unsigned int offset)
{
	struct frost_memerr *me = dev_get_drvdata(dev);

	return sysfs_emit(buf, "%u\n", memerr_read(me, offset));
}

static ssize_t memerr_show64(struct device *dev, char *buf, unsigned int offset)
{
	struct frost_memerr *me = dev_get_drvdata(dev);

	return sysfs_emit(buf, "%#llx\n", readq(me->base + offset));
}

#define MEMERR_ATTR(name, show, offset)                                          \
	static ssize_t name##_show(struct device *dev, struct device_attribute *attr, \
				   char *buf)                                         \
	{                                                                            \
		return show(dev, buf, offset);                                       \
	}                                                                            \
	static DEVICE_ATTR_RO(name)

MEMERR_ATTR(ce_count, memerr_show32, MEMERR_CE_COUNT);
MEMERR_ATTR(ue_count, memerr_show32, MEMERR_UE_COUNT);
MEMERR_ATTR(axi_read_errors, memerr_show32, MEMERR_AXI_RD_ERRS);
MEMERR_ATTR(axi_write_errors, memerr_show32, MEMERR_AXI_WR_ERRS);
MEMERR_ATTR(ecc_polls, memerr_show32, MEMERR_ECC_POLLS);
MEMERR_ATTR(ce_addr, memerr_show64, MEMERR_CE_ADDR);
MEMERR_ATTR(ue_addr, memerr_show64, MEMERR_UE_ADDR);

#define MEMERR_COUNTER_ATTR(name) \
	static ssize_t name##_show(struct device *dev, struct device_attribute *attr, \
				  char *buf) \
	{ \
		struct frost_memerr *me = dev_get_drvdata(dev); \
		\
		return sysfs_emit(buf, "%lld\n", atomic64_read(&me->name)); \
	} \
	static DEVICE_ATTR_RO(name)

MEMERR_COUNTER_ATTR(scrubbed_lines);
MEMERR_COUNTER_ATTR(scrub_skipped);
MEMERR_COUNTER_ATTR(patrol_lines);
MEMERR_COUNTER_ATTR(patrol_passes);

static ssize_t ecc_active_show(struct device *dev, struct device_attribute *attr,
			       char *buf)
{
	struct frost_memerr *me = dev_get_drvdata(dev);

	return sysfs_emit(buf, "%u\n", !!(memerr_read(me, MEMERR_CAPS) & MEMERR_CAPS_ECC));
}
static DEVICE_ATTR_RO(ecc_active);

static struct attribute *frost_memerr_attrs[] = {
	&dev_attr_ecc_active.attr,
	&dev_attr_ecc_polls.attr,
	&dev_attr_ce_count.attr,
	&dev_attr_ue_count.attr,
	&dev_attr_axi_read_errors.attr,
	&dev_attr_axi_write_errors.attr,
	&dev_attr_ce_addr.attr,
	&dev_attr_ue_addr.attr,
	&dev_attr_scrubbed_lines.attr,
	&dev_attr_scrub_skipped.attr,
	&dev_attr_patrol_lines.attr,
	&dev_attr_patrol_passes.attr,
	NULL,
};
ATTRIBUTE_GROUPS(frost_memerr);

static void frost_memerr_stop(void *data)
{
	struct frost_memerr *me = data;

	writel(0, me->base + MEMERR_IRQ_EN);
	/* Block a pending MSI before cancelling the work its handler queues. */
	disable_irq(me->irq);
	cancel_delayed_work_sync(&me->unmask_work);
	/* A handler or the work can have written IRQ_EN since the first mask. */
	writel(0, me->base + MEMERR_IRQ_EN);
	if (me->deferred_ce_valid)
		atomic64_inc(&me->scrub_skipped);
	debugfs_remove_recursive(me->debugfs);
	cancel_delayed_work_sync(&me->patrol_work);
	cancel_work_sync(&me->scrub_work);
}

static int frost_memerr_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct frost_memerr *me;
	u32 caps;
	int irq;
	int err;

	me = devm_kzalloc(dev, sizeof(*me), GFP_KERNEL);
	if (!me)
		return -ENOMEM;
	me->dev = dev;
	INIT_KFIFO(me->scrub_queue);
	spin_lock_init(&me->scrub_lock);
	INIT_WORK(&me->scrub_work, frost_memerr_scrub_work);
	INIT_DELAYED_WORK(&me->patrol_work, frost_memerr_patrol_work);
	INIT_DELAYED_WORK(&me->unmask_work, frost_memerr_unmask_work);
	me->base = devm_platform_ioremap_resource(pdev, 0);
	if (IS_ERR(me->base))
		return PTR_ERR(me->base);
	irq = platform_get_irq(pdev, 0);
	if (irq < 0)
		return irq;
	me->irq = irq;
	me->reg_addr = platform_get_resource(pdev, IORESOURCE_MEM, 0)->start;
	platform_set_drvdata(pdev, me);

	caps = memerr_read(me, MEMERR_CAPS);
	if (FIELD_GET(MEMERR_CAPS_VERSION, caps) != 1)
		return dev_err_probe(dev, -ENODEV, "unknown version, CAPS %#x\n", caps);

	writel(0, me->base + MEMERR_IRQ_EN);
	/* An MSI already in flight must not race the probe's address samples. */
	err = devm_request_irq(dev, irq, frost_memerr_irq, IRQF_NO_AUTOEN,
			       dev_name(dev), me);
	if (err)
		return dev_err_probe(dev, err, "requesting IRQ %d\n", irq);
	/*
	 * Stop before devres releases the IRQ and MMIO. On failure the IRQ
	 * is still disabled and no work has been queued, so skip stop.
	 */
	err = devm_add_action(dev, frost_memerr_stop, me);
	if (err)
		return err;
	/* Report what arrived between the unit's reset and now. */
	frost_memerr_drain(me, memerr_read(me, MEMERR_STATUS) & MEMERR_ALL, true);
	enable_irq(irq);
	writel(MEMERR_ALL, me->base + MEMERR_IRQ_EN);
	me->debugfs = debugfs_create_dir(KBUILD_MODNAME, NULL);
	debugfs_create_file_unsafe("scrub", 0200, me->debugfs, me, &memerr_scrub_fops);
	debugfs_create_file("selftest", 0400, me->debugfs, me, &memerr_selftest_fops);
	if (patrol_seconds) {
		walk_iomem_res_desc(IORES_DESC_NONE,
				    IORESOURCE_SYSTEM_RAM | IORESOURCE_BUSY,
				    0, U64_MAX, me, memerr_count_ram);
		if (me->ram_lines) {
			me->patrol_batch = clamp_t(u64,
				div64_u64(me->ram_lines, (u64)patrol_seconds * 10),
				1, MEMERR_PATROL_BATCH_MAX);
			me->patrol_start = get_jiffies_64();
			schedule_delayed_work(&me->patrol_work, 1);
		}
	}
	dev_info(dev, "memory error reporting, ECC %s\n",
		 (caps & MEMERR_CAPS_ECC) ? "active" : "not reported");
	return 0;
}

static const struct of_device_id frost_memerr_of_match[] = {
	{ .compatible = "frost,memory-error" },
	{ }
};
MODULE_DEVICE_TABLE(of, frost_memerr_of_match);

static struct platform_driver frost_memerr_driver = {
	.probe = frost_memerr_probe,
	.driver = {
		.name = KBUILD_MODNAME,
		.of_match_table = frost_memerr_of_match,
		.dev_groups = frost_memerr_groups,
		.suppress_bind_attrs = true,
	},
};
module_platform_driver(frost_memerr_driver);

MODULE_DESCRIPTION("FROST memory error unit driver");
/* The DKMS package version: PACKAGE_VERSION in dkms.conf matches it */
MODULE_VERSION("1.7");
MODULE_LICENSE("Dual BSD/GPL");
