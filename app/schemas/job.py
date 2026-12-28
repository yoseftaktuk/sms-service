from pydantic import BaseModel


class AchnasotSyncResponse(BaseModel):
    status: str
    last_id: int | None = None
    fetched: int = 0
    sent: int = 0


class GateForwardRetryResponse(BaseModel):
    status: str
    released: int = 0
    attempted: int = 0
    finished: int = 0
    pending: int = 0
    blocked: int = 0
