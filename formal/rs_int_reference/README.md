# Integer station reference

`reservation_station.reference.sv` is an unchanged copy from commit
`c623d50f2d5009fdfe91ee871d4303d720a713c3` (Git blob
`4e000551acbc6d848589558b4f70b239dbd9639c`). Both copies use the same
package, selectors and memory implementations. The comparison covers
changes to tag matching, issue selection, the second-port hint and lane
validity. It holds the admission inputs at their original defaults and
compares the admitted lanes with the reference's valid lanes. A fast
test verifies the reference bytes without requiring repository history.
