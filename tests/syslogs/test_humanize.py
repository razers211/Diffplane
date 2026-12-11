"""Syslog messages in plain words, in the forms V300 switches send them."""

import pytest

from syslogs.humanize import humanize
from syslogs.parse import parse

LINK_UP = ("%%01IFNET/2/linkDown_clear(l):CID=0x807a0427-alarmID=0x08520003-clearType=service_resume;The interface status "
           "changes. (ifName=100GE1/0/6, AdminStatus=UP, OperStatus=UP, Reason=Interface physical link is up, mainIfname=100GE1/0/6)")
LACP = ("CID=0x804804b5;The LACP state is down. (PortName=10GE1/0/1, TrunkName=Eth-Trunk1, LastReceivePacketTime=[2026-12-06 "
        "22:46:03:645], Reason=The interface went down physically or flapped to down. Please check the interface's status, duplex mode, bandwidth, and so on.)")


def test_an_alarm_stored_without_its_tag_is_read_with_it():
    h = humanize("", LINK_UP)
    assert h["tag"] == "IFNET/2/linkDown_clear" and h["module"] == "Interfaces" and h["state"] == "cleared"
    assert h["summary"] == "100GE1/0/6 is up again"
    assert ["Reason", "Interface physical link is up"] in h["details"]


def test_the_receiver_now_keeps_an_alarm_tag():
    got = parse(b"<186>Dec 11 2026 16:09:10 spine1 " + LINK_UP.encode())
    assert got["tag"] == "IFNET/2/linkDown_clear" and got["message"].startswith("CID=0x807a0427")


def test_values_with_commas_stay_whole_and_brackets_and_indexes_go():
    h = humanize("LACP/4/LACP_STATE_DOWN", LACP)
    assert h["summary"] == "10GE1/0/1 stopped working in Eth-Trunk1 (LACP down)"
    assert dict(h["details"])["Reason"].endswith("bandwidth, and so on.")
    assert dict(h["details"])["LastReceivePacketTime"] == "2026-12-06 22:46:03:645"


@pytest.mark.parametrize("tag, message, summary", [
    ("RM/4/RM_ADD_DEFAULTRT", "CID=0x80717545;The default route is added. (AddrFamily=IPv4, InstanceID=FW, ProtocolID=BGP, "
     "SubProtocolID=EBGP, Nexthop=198.51.100.1, IndirectID=16777583)", "Default route ebgp via 198.51.100.1 added to FW"),
    ("INFO/4/IM_LOGFILE_AGING_DELETE", "CID=0x8060040b;One log file was deleted due to aging. (LogFileName=1#flash:/logfile/pads/p.zip)",
     "Routine: an old log file was deleted to free flash (p.zip)"),
    ("MSTP/4/MSTPLOG_PROPORT_STATE_FORWARDING", "CID=0x80547551;The MSTP process's port has been set to forwarding state. "
     "(ProcessID=0, PortID=6, IfIndex=10, PortName=100GE1/0/6, PwName=-)", "Spanning tree set 100GE1/0/6 to forwarding"),
    ("MSTP/4/RECEIVE_MSTITC", "CID=0x80547551;MSTP received BPDU with TC, MSTP process 0 instance 0, port name is 100GE1/0/6, "
     "pwName is -. (VlanId=0, SrcMac=64c3-94d7-0291)", "Spanning tree topology change received on 100GE1/0/6"),
    ("HPP/4/HOST_KPI_ABNORMAL", "Service=hppd[8751]0;The number of discarded packets on the host changed suddenly. (SlotID=1/1)",
     "The number of discarded packets on the host changed suddenly"),   # unknown type: VRP's own sentence
    ("", "plain text from something else", "plain text from something else"),
])
def test_known_types_get_a_sentence_and_the_rest_keep_vrps(tag, message, summary):
    h = humanize(tag, message)
    assert h["summary"] == summary
    assert not {"IfIndex", "IndirectID", "PortID", "PwName"} & {k for k, _ in h["details"]}
