"""请求数据模型。"""
from typing import Annotated, List

from pydantic import BaseModel, Field


class ScoreIn(BaseModel):
    work_id: int
    # 0~100 的整数分；strict 拒绝布尔、浮点与数字字符串。
    score: Annotated[int, Field(strict=True, ge=0, le=100)]


class SubmissionIn(BaseModel):
    """整份报送：未列出的获派作品视为缺项；重复报送即整份换报，覆盖旧报送。"""

    scores: List[ScoreIn] = []
