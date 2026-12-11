from gemini_task_agent.tunnel import dns_name_from_status


def test_dns_name_strips_trailing_dot():
    data = {"Self": {"DNSName": "gemini-task-agent.tail1234.ts.net."}}
    assert dns_name_from_status(data) == "gemini-task-agent.tail1234.ts.net"


def test_dns_name_missing():
    assert dns_name_from_status({}) == ""
    assert dns_name_from_status({"Self": {}}) == ""
