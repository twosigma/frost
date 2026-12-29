#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

################################################################################
#
# FROST userspace stress and diagnostic programs.
#
################################################################################

FROST_STRESS_VERSION = 1.0
FROST_STRESS_SITE = $(BR2_EXTERNAL_FROST_PATH)/package/frost-stress/src
FROST_STRESS_SITE_METHOD = local
FROST_STRESS_LICENSE = Apache-2.0
FROST_STRESS_LICENSE_FILES =

# The stress program reads time. Preserve the compiler wrapper's target
# when explicitly passing -march, including any configured ISA extensions.
FROST_STRESS_COUNTER = $(if $(filter zicntr,$(subst _, ,$(GCC_TARGET_ARCH))),,_zicntr)

define FROST_STRESS_BUILD_CMDS
	$(TARGET_CC) $(TARGET_CFLAGS) $(TARGET_LDFLAGS) \
		-march=$(GCC_TARGET_ARCH)$(FROST_STRESS_COUNTER) \
		-o $(@D)/frost_stress $(@D)/frost_stress.c
	$(TARGET_CC) $(TARGET_CFLAGS) $(TARGET_LDFLAGS) \
		-o $(@D)/frost_sigprobe $(@D)/frost_sigprobe.c
	$(TARGET_CC) $(TARGET_CFLAGS) $(TARGET_LDFLAGS) \
		-o $(@D)/frost_nettest $(@D)/frost_nettest.c
	$(TARGET_CC) $(TARGET_CFLAGS) $(TARGET_LDFLAGS) \
		-march=rv64gc -mabi=lp64d -fno-tree-vectorize -fno-builtin \
		-o $(@D)/frost_isa_probe $(@D)/frost_isa_probe.c \
		$(@D)/frost_isa_probe_asm.S
	$(TARGET_CC) $(TARGET_CFLAGS) $(TARGET_LDFLAGS) \
		-march=rv64gc -mabi=lp64d -fno-tree-vectorize -fno-builtin \
		-o $(@D)/frost_supm_probe $(@D)/frost_supm_probe.c
endef

define FROST_STRESS_INSTALL_TARGET_CMDS
	$(INSTALL) -D -m 0755 $(@D)/frost_stress \
		$(TARGET_DIR)/usr/bin/frost_stress
	$(INSTALL) -D -m 0755 $(@D)/frost_sigprobe \
		$(TARGET_DIR)/usr/bin/frost_sigprobe
	$(INSTALL) -D -m 0755 $(@D)/frost_nettest \
		$(TARGET_DIR)/usr/bin/frost_nettest
	$(INSTALL) -D -m 0755 $(@D)/frost_isa_probe \
		$(TARGET_DIR)/usr/bin/frost_isa_probe
	$(INSTALL) -D -m 0755 $(@D)/frost_supm_probe \
		$(TARGET_DIR)/usr/bin/frost_supm_probe
endef

$(eval $(generic-package))
