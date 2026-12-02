from flai_sdk.models.base import BaseModel


class FlowNodeExecutionFile(BaseModel):

    def __init__(self, flow_node_execution_id: str, filename: str, file_hash: str, storage_type: str = '', dataset_id: str = '', status: str = '', message: str = '', billing: dict = {}):
        self.flow_node_execution_id = flow_node_execution_id
        self.filename = filename
        self.storage_type = storage_type
        self.dataset_id = dataset_id
        self.file_hash = file_hash
        self.status = status
        self.message = message
        self.billing = billing

        
class CheckProcessingFlowNodeExecutionFile(BaseModel):

    def __init__(self, flow_node_execution_id: str, filename: str, file_hash: str = None, storage_type: str = None, dataset_id: str = None, status: str = None, message: str = None, task_name: str = None, billing: dict = {}, ray_node_id: str = None, attempt_id: str = None):
        self.flow_node_execution_id = flow_node_execution_id
        self.filename = filename
        self.storage_type = storage_type
        self.dataset_id = dataset_id
        self.file_hash = file_hash
        self.status = status
        self.message = message
        self.task_name = task_name
        self.billing = billing
        self.ray_node_id = ray_node_id
        # The attempt a `processing` update belongs to (flai-be#356). The same id on every delivery of
        # one start, so flai-be counts a file's runs by attempt, not by delivery. Left off the body
        # when not given, so callers that don't name attempts send what they always sent.
        if attempt_id is not None:
            self.attempt_id = attempt_id


class FlowNodeExecution(BaseModel):

    def __init__(self, status: str, message: str = None, task_id: str = None, started_at: str = None, finished_at: str = None):
        self.status = status
        self.message = message
        self.task_id = task_id
        self.started_at = started_at
        self.finished_at = finished_at


class FlowNodeDistributedExecution(BaseModel):

    def __init__(self, flow_node_execution_id: str, execution_time: float, runtime_environment: str, distributed_queue: str = ''):
        self.flow_node_execution_id = flow_node_execution_id
        self.execution_time = execution_time
        self.runtime_environment = runtime_environment
        self.distributed_queue = distributed_queue
