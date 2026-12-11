"""前后端共享的请求约束，坐标统一采用原图像素。"""

from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, field_validator

ImageId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
SceneId = Annotated[str, Field(pattern=r"^(?:default|[a-f0-9]{32})$")]
Coordinate = Annotated[float, Field(ge=0, allow_inf_nan=False)]
ImageRole = Literal["source", "target"]


class ModelConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str = Field(min_length=1, max_length=2048)
    model: str = Field(default="", max_length=200)
    # 与连接一起保存；旧配置缺省为 0，拒绝字符串、布尔值和非有限数。
    temperature: float = Field(default=0.0, ge=0, le=2, allow_inf_nan=False, strict=True)
    # null 保留同 URL 的已保存 Key，空字符串明确清除，SecretStr 避免调试输出泄密。
    api_key: SecretStr | None = Field(default=None, max_length=4096)
    # 前端只提交历史 ID，密钥始终留在后端。
    history_id: ImageId | None = None

    @field_validator("base_url")
    @classmethod
    def valid_url(cls, value):
        value = value.strip().rstrip("/")
        try:
            url = urlsplit(value)
            valid = (url.scheme in {"http", "https"} and url.hostname and url.port != 0
                     and url.username is None and url.password is None and not url.query and not url.fragment
                     and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
                     and "\\" not in value)
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("请填写完整 HTTP(S) 接口根地址，不包含用户名、密码、查询参数或片段")
        return value

    @field_validator("model")
    @classmethod
    def valid_model(cls, value):
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("模型名称不能包含控制字符")
        return value.strip()

    @field_validator("api_key")
    @classmethod
    def valid_key(cls, value):
        if value is not None:
            key = value.get_secret_value().strip()
            if any(not 32 <= ord(char) < 127 for char in key):
                raise ValueError("API Key 只能包含可打印的 ASCII 字符")
            return SecretStr(key)
        return value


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


class SceneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value):
        # 场景名是目录显示名称，禁止路径分隔符和控制字符，磁盘路径只使用服务端 ID。
        name = value.strip()
        if not name or name in {".", ".."} or any(char in "/\\" or ord(char) < 32 or ord(char) == 127 for char in name):
            raise ValueError("场景名不能为空或包含路径分隔符、控制字符")
        return name


class SavedExamples(BaseModel):
    # 单张历史图允许只有负例或没有框，检索时才要求正例。
    model_config = ConfigDict(extra="forbid")
    examples: list[Example] = Field(max_length=24)


class SavedInstruction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # 去除首尾空白后验证，历史中不保存空白条目。
    text: Annotated[str, Field(min_length=1, max_length=2000)]

    @field_validator("text")
    @classmethod
    def valid_text(cls, value):
        if not value.strip():
            raise ValueError("补充检索要求不能为空")
        return value.strip()


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    examples: list[Example] = Field(min_length=1, max_length=24)
    image_ids: list[ImageId] = Field(min_length=1)
    instruction: str = Field(default="", max_length=2000)
    # 每次检索独立选择思考模式，避免不同用户或任务相互影响。
    deep_thinking: StrictBool = False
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
