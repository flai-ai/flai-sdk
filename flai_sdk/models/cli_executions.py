from flai_sdk.models.base import BaseModel


class CliExecution(BaseModel):

    def __init__(self,
                 flow_id: str,
                 status: str                  = '',
                 finished_at: str             = '',
                 node_completed_payload: dict = {},
                 cli_license_id: str          = '',
                 flow_execution_id: str       = None,
                 metadata: dict               = {},
                 cortex_version: str          = None,
                 end_client_id: str           = None,
                ):
        self.finished_at            = finished_at
        self.status                 = status
        self.flow_id                = flow_id
        self.node_completed_payload = node_completed_payload
        self.cli_license_id         = cli_license_id
        self.flow_execution_id      = flow_execution_id
        self.metadata               = metadata
        self.cortex_version         = cortex_version
        # the licence holder's own customer the run is for (shared licences); None: not named
        self.end_client_id          = end_client_id


class CliExecutionPartialUpdate(BaseModel):
    def __init__(self, flow_id: str, partial_update_payload: dict = {}):
        self.flow_id = flow_id
        self.partial_update_payload = partial_update_payload
