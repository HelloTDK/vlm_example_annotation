"""前后端共享的请求约束，坐标统一采用原图像素。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ImageId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
Coordinate = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class Example(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_id: ImageId
    kind: Literal["positive", "negative"]
    bbox: tuple[Coordinate, Coordinate, Coordinate, Coordinate]
    label: str = Field(default="目标", min_length=1, max_length=80)

    @field_validator("bbox")
    @classmethod
    def valid_bbox(cls, value):
        # 拒绝倒置和过小选框，避免发送无效裁剪图给模型。
        if value[2] - value[0] < 4 or value[3] - value[1] < 4:
            raise ValueError("选框的宽和高至少为 4 个像素")
        return value

    @field_validator("label")
    @classmethod
    def valid_label(cls, value):
        if not value.strip():
            raise ValueError("类别名称不能为空")
        return value.strip()


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    examples: list[Example] = Field(min_length=1, max_length=24)
    image_ids: list[ImageId] = Field(min_length=1, max_length=50)
    instruction: str = Field(default="", max_length=2000)
    min_confidence: float = Field(default=0.25, ge=0, le=1, allow_inf_nan=False)

    @field_validator("examples")
    @classmethod
    def has_positive(cls, value):
        if not any(example.kind == "positive" for example in value):
            raise ValueError("请至少添加一个正样例")
        return value

    @field_validator("image_ids")
    @classmethod
    def unique_images(cls, value):
        # 保留上传顺序，避免同一张目标图片被重复推理。
        return list(dict.fromkeys(value))
