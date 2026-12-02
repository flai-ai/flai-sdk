from flai_sdk.models.cli_executions import CliExecution


def test_a_run_names_its_end_client():
    body = CliExecution(flow_id="flow-1", status="processing", end_client_id="acme").dict()
    assert body["end_client_id"] == "acme"
    assert body["flow_id"] == "flow-1"


def test_a_run_without_an_end_client_sends_none():
    assert CliExecution(flow_id="flow-1").dict()["end_client_id"] is None
