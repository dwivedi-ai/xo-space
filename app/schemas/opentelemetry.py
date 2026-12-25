"""What exporting telemetry sends."""

from typing import Dict, Optional

from pydantic import BaseModel


class OTLPExportRequest(BaseModel):
    endpoint: Optional[str] = None
    headers: Optional[Dict[str, str]] = None
