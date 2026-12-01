"""
Mnemosyne 插件初始化逻辑
包含配置加载、Schema 定义、Milvus 连接和设置、其他组件初始化等。
"""

import platform
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

try:
    from pymilvus import CollectionSchema, DataType, FieldSchema
except ImportError:
    CollectionSchema = None
    FieldSchema = None

    class DataType:
        """Small fallback matching the Milvus dtype names used in schema dicts."""

        INT64 = "INT64"
        VARCHAR = "VARCHAR"
        FLOAT_VECTOR = "FLOAT_VECTOR"
        BINARY_VECTOR = "BINARY_VECTOR"


from astrbot.api import logger as init_logger
from astrbot.api.star import StarTools

from ..memory_manager.context_manager import ConversationContextManager
from ..memory_manager.message_counter import MessageCounter

# 导入必要的类型和模块
from .constants import (
    DEFAULT_COLLECTION_NAME,
    DEFAULT_EMBEDDING_DIM,
    DEFAULT_OUTPUT_FIELDS,
    PRIMARY_FIELD_NAME,
    SESSION_ID_MAX_LENGTH,
    VECTOR_FIELD_NAME,
)

# 类型提示，避免循环导入
if TYPE_CHECKING:
    from ..main import Mnemosyne

def _default_search_params(index_params: dict) -> dict:
    """按索引类型生成 Milvus 默认搜索参数。"""
    index_type = str(index_params.get("index_type", "AUTOINDEX")).upper()
    params = {
        "IVF_FLAT": {"nprobe": 10},
        "IVF_SQ8": {"nprobe": 10},
        "IVF_PQ": {"nprobe": 10},
        "HNSW": {"ef": 64},
        "DISKANN": {"search_list": 16},
    }.get(index_type, {})
    return {
        "metric_type": index_params.get("metric_type", "L2"),
        "params": params,
    }


@dataclass
class GenericFieldSchema:
    """Minimal schema field used when pymilvus is unavailable."""

    name: str
    dtype: object
    is_primary: bool = False
    auto_id: bool = False
    description: str = ""
    params: dict = field(default_factory=dict)


@dataclass
class GenericCollectionSchema:
    """Minimal collection schema used by non-Milvus backends."""

    fields: list[GenericFieldSchema]
    description: str = ""
    primary_field: str | None = None
    enable_dynamic_field: bool = False


def _build_field_schema(**kwargs):
    if FieldSchema is not None:
        return FieldSchema(**kwargs)

    field_kwargs = dict(kwargs)
    params = {}
    for key in ("dim", "max_length"):
        if key in field_kwargs:
            params[key] = field_kwargs.pop(key)
    return GenericFieldSchema(params=params, **field_kwargs)


def _build_collection_schema(**kwargs):
    if CollectionSchema is not None:
        return CollectionSchema(**kwargs)
    return GenericCollectionSchema(**kwargs)


def _schema_to_dict(schema) -> dict:
    if isinstance(schema, dict):
        return schema
    if CollectionSchema is not None and isinstance(schema, CollectionSchema):
        from ..memory_manager.vector_db.schema_utils import collection_schema_to_dict

        return collection_schema_to_dict(schema)

    fields = []
    for field_obj in getattr(schema, "fields", []) or []:
        field_dict = {
            "name": getattr(field_obj, "name", ""),
            "dtype": getattr(field_obj, "dtype", None),
        }
        for attr in ("is_primary", "auto_id", "is_nullable", "description"):
            if hasattr(field_obj, attr):
                value = getattr(field_obj, attr)
                if value is not None:
                    field_dict[attr] = value
        params = getattr(field_obj, "params", None) or {}
        if "max_length" in params:
            field_dict["max_length"] = params["max_length"]
        if "dim" in params:
            field_dict["dim"] = params["dim"]
        fields.append(field_dict)

    return {
        "fields": fields,
        "description": getattr(schema, "description", ""),
        "primary_field": getattr(schema, "primary_field", None),
        "enable_dynamic_field": getattr(schema, "enable_dynamic_field", False),
    }


def initialize_config_check(plugin: "Mnemosyne"):
    """
    一些必要的参数检查可以放在这里

    B0 修复: 修正配置验证逻辑
    """
    astrbot_config = plugin.context.get_config()
    # ------ 检查num_pairs ------
    num_pairs = plugin.config["num_pairs"]
    # num_pairs 表示对话轮数（一问一答算1轮）
    # 需要转换为消息数量（num_pairs * 2）与 AstrBot 的 max_context_length 比较
    # 兼容性修复：AstrBot 4.28 起 provider_settings.max_context_length 迁移到
    # agent_runner.config.compression.max_turns，4.30 起进一步迁移到
    # agent.config.compression.max_turns。按旧键 -> 4.30 -> 4.28/4.29 依次读取，
    # 均缺失时按 -1（不限制）处理。
    cfg = astrbot_config or {}
    astrbot_max_context_length = cfg.get("provider_settings", {}).get(
        "max_context_length"
    )
    if astrbot_max_context_length is None:
        astrbot_max_context_length = (
            cfg.get("agent", {})
            .get("config", {})
            .get("compression", {})
            .get("max_turns")
        )
    if astrbot_max_context_length is None:
        astrbot_max_context_length = (
            cfg.get("agent_runner", {})
            .get("config", {})
            .get("compression", {})
            .get("max_turns", -1)
        )
    # 修复：放宽限制，允许 num_pairs 最大等于 astrbot_max_context_length
    # 一轮对话包含用户和助手两条消息，但总结时不必强制要求小于 max_context_length 的一半
    if astrbot_max_context_length > 0 and num_pairs > astrbot_max_context_length:
        # 安全处理：不在异常消息中暴露具体配置值
        error_detail = f"num_pairs({num_pairs})不能大于astrbot的配置(最多携带对话数量):{astrbot_max_context_length}"
        init_logger.error(error_detail)
        raise ValueError(
            "配置错误：num_pairs 的值超过了 AstrBot 的最大上下文长度限制。请检查配置文件并调整 num_pairs 的值。"
        )
    elif astrbot_max_context_length == 0:
        # 安全处理：不在异常消息中暴露具体配置值
        error_detail = (
            f"astrbot 的最大上下文长度配置值为 {astrbot_max_context_length}，必须大于0"
        )
        init_logger.error(error_detail)
        raise ValueError(
            "配置错误：AstrBot 的最大上下文长度必须大于0。请检查 AstrBot 配置文件中的 max_context_length 设置。"
        )
    # ------ num_pairs ------

    # ------ 检查contexts_memory_len ------
    contexts_memory_len = plugin.config.get("contexts_memory_len", 0)
    if (
        astrbot_max_context_length > 0
        and contexts_memory_len > astrbot_max_context_length
    ):
        # 安全处理：不在异常消息中暴露具体配置值
        error_detail = f"contexts_memory_len({contexts_memory_len})不能大于astrbot的配置:{astrbot_max_context_length}"
        init_logger.error(error_detail)
        raise ValueError(
            "配置错误：contexts_memory_len 的值超过了 AstrBot 的最大上下文长度限制。请检查配置文件。"
        )
    # ------ contexts_memory_len ------


def initialize_config_and_schema(plugin: "Mnemosyne"):
    """解析配置、验证和定义模式/索引参数。"""
    init_logger.debug("开始初始化配置和 Schema...")
    try:
        # 优先尝试从 embedding_provider 动态获取维度
        embedding_dim = None

        # 尝试从已经初始化的 embedding_provider 获取维度
        if hasattr(plugin, "embedding_provider") and plugin.embedding_provider:
            try:
                dim = getattr(plugin.embedding_provider, "embedding_dim", None)
                if not dim and callable(
                    getattr(plugin.embedding_provider, "get_dim", None)
                ):
                    dim = plugin.embedding_provider.get_dim()

                if dim and isinstance(dim, int) and dim > 0:
                    embedding_dim = dim
                    plugin.config["embedding_dim"] = dim
                    init_logger.info(f"从 embedding_provider 获取到向量维度: {dim}")
            except Exception as e:
                init_logger.debug(f"尝试从 embedding_provider 获取维度时出错: {e}")

        # 如果无法从 provider 获取，尝试从配置文件读取
        if embedding_dim is None:
            embedding_dim = plugin.config.get("embedding_dim", None)
            if embedding_dim and isinstance(embedding_dim, int) and embedding_dim > 0:
                init_logger.info(f"从配置文件获取到 embedding_dim: {embedding_dim}")

        # 如果仍然没有有效值，使用默认值
        if (
            embedding_dim is None
            or not isinstance(embedding_dim, int)
            or embedding_dim <= 0
        ):
            init_logger.warning(
                f"无法从 embedding_provider 或配置获取有效的 embedding_dim，使用默认值 {DEFAULT_EMBEDDING_DIM}。"
                f"注意：如果实际模型维度与默认值不匹配，可能导致无法存储记忆。"
            )
            embedding_dim = DEFAULT_EMBEDDING_DIM

        fields = [
            _build_field_schema(
                name=PRIMARY_FIELD_NAME,
                dtype=DataType.INT64,
                is_primary=True,
                auto_id=True,
                description="唯一记忆标识符",
            ),
            _build_field_schema(
                name="personality_id",
                dtype=DataType.VARCHAR,
                max_length=256,
                description="与记忆关联的角色ID",
            ),
            _build_field_schema(
                name="session_id",
                dtype=DataType.VARCHAR,
                max_length=SESSION_ID_MAX_LENGTH,
                description="会话ID",
            ),
            _build_field_schema(
                name="content",
                dtype=DataType.VARCHAR,
                max_length=4096,
                description="记忆内容（摘要或片段）",
            ),  # 增加了长度限制
            _build_field_schema(
                name=VECTOR_FIELD_NAME,
                dtype=DataType.FLOAT_VECTOR,
                dim=embedding_dim,
                description="记忆的嵌入向量",
            ),
            _build_field_schema(
                name="create_time",
                dtype=DataType.INT64,
                description="创建记忆时的时间戳（Unix epoch）",
            ),
        ]

        plugin.collection_name = plugin.config.get(
            "collection_name", DEFAULT_COLLECTION_NAME
        )
        plugin.collection_schema = _build_collection_schema(
            fields=fields,
            description=f"长期记忆存储: {plugin.collection_name}",
            primary_field=PRIMARY_FIELD_NAME,
            enable_dynamic_field=plugin.config.get(
                "enable_dynamic_field", False
            ),  # 是否允许动态字段
        )
        plugin.collection_schema_dict = _schema_to_dict(plugin.collection_schema)

        # 定义索引参数
        plugin.index_params = plugin.config.get(
            "index_params",
            {
                "metric_type": "L2",  # 默认度量类型
                "index_type": "AUTOINDEX",  # 默认索引类型
                "params": {},
            },
        )
        # 定义搜索参数
        plugin.search_params = plugin.config.get(
            "search_params",
            _default_search_params(plugin.index_params),
        )

        plugin.output_fields_for_query = plugin.config.get(
            "output_fields", DEFAULT_OUTPUT_FIELDS
        )
        # 确保主键总是在输出字段中 (Milvus 可能默认包含，但明确指定更安全)
        # if PRIMARY_FIELD_NAME not in plugin.output_fields_for_query:
        #     plugin.output_fields_for_query.append(PRIMARY_FIELD_NAME)

        init_logger.debug(f"集合 Schema 定义完成: '{plugin.collection_name}'")
        init_logger.debug(f"索引参数: {plugin.index_params}")
        init_logger.debug(f"搜索参数: {plugin.search_params}")
        init_logger.debug(f"查询输出字段: {plugin.output_fields_for_query}")
        init_logger.debug("配置和 Schema 初始化成功。")

    except Exception as e:
        init_logger.error(f"初始化配置和 Schema 失败: {e}", exc_info=True)
        raise  # 重新抛出异常，以便在主 __init__ 中捕获


def initialize_vector_db(plugin: "Mnemosyne", plugin_data_dir: str | None = None):
    """
    初始化向量数据库（支持多种数据库类型）
    根据配置中的 vector_db_type 选择并初始化相应的数据库

    Args:
        plugin: Mnemosyne 插件实例
        plugin_data_dir: 插件数据目录路径，必须从 main.py 传入
    """
    init_logger.debug("开始初始化向量数据库...")

    # 验证必须的 plugin_data_dir 参数
    if plugin_data_dir is None:
        init_logger.error("initialize_vector_db 必须接收 plugin_data_dir 参数")
        raise ValueError("plugin_data_dir 参数不能为 None，必须从 main.py 传入")

    # 获取数据库类型配置
    db_type = plugin.config.get("vector_db_type", "chroma").lower()
    init_logger.info(f"配置的向量数据库类型: {db_type}")

    # Windows 下 Milvus Lite 不支持，给出明确提示而非在连接时才报错。
    if db_type == "milvus" and platform.system() == "Windows":
        lite_path = plugin.config.get("milvus_lite_path", "")
        address = plugin.config.get("address", "")
        if lite_path and not address:
            init_logger.warning(
                "检测到 Windows 系统且仅配置了 milvus_lite_path。"
                "Milvus Lite 不支持 Windows，请在配置中改用 address 连接标准 Milvus 服务，"
                "或将 vector_db_type 切换为 chroma 以使用本地模式。"
            )

    try:
        # 使用工厂模式创建数据库实例
        from ..memory_manager.vector_db.factory import VectorDatabaseFactory

        vector_db = VectorDatabaseFactory.create_vector_db(
            db_type=db_type, config=plugin.config, plugin_data_dir=plugin_data_dir
        )

        # 保存数据库实例（兼容旧代码）
        plugin.vector_db = vector_db
        plugin.milvus_adapter = None
        plugin.milvus_manager = None

        # 如果是 Milvus，保持向后兼容
        if db_type == "milvus":
            plugin.milvus_adapter = vector_db
            plugin.milvus_manager = vector_db._manager

        init_logger.info(f"✅ {db_type.capitalize()} 向量数据库已初始化")

        # 设置集合和索引
        init_logger.debug("开始设置向量数据库集合和索引...")
        setup_vector_db_collection_and_index(plugin, skip_if_not_ready=True)
        init_logger.info("向量数据库集合和索引设置流程已调用")

        init_logger.debug("向量数据库初始化流程成功完成")

    except Exception as e:
        init_logger.error(f"向量数据库初始化或设置过程中发生错误: {e}", exc_info=True)
        plugin.vector_db = None
        plugin.milvus_manager = None
        plugin.milvus_adapter = None
        # 不再抛出异常，允许插件以降级模式运行


def initialize_milvus(plugin: "Mnemosyne", plugin_data_dir: str | None = None):
    """
    初始化 MilvusManager（保留用于向后兼容）

    注意：此函数已被 initialize_vector_db 替代，
    建议使用新函数以支持多种数据库类型。

    Args:
        plugin: Mnemosyne 插件实例
        plugin_data_dir: 插件数据目录路径，必须从 main.py 传入
    """
    init_logger.warning(
        "initialize_milvus 已被弃用，建议使用 initialize_vector_db。将自动调用新函数..."
    )
    initialize_vector_db(plugin, plugin_data_dir)
    return


def setup_vector_db_collection_and_index(
    plugin: "Mnemosyne", skip_if_not_ready: bool = False
):
    """
    确保向量数据库集合和索引存在并已加载（支持多种数据库类型）

    Args:
        plugin: Mnemosyne 插件实例
        skip_if_not_ready: 如果为 True，当 embedding_provider 未就绪时跳过集合创建
    """
    # 获取数据库实例
    vector_db = getattr(plugin, "vector_db", None)

    schema_dict = getattr(plugin, "collection_schema_dict", None)
    if not schema_dict and getattr(plugin, "collection_schema", None):
        schema_dict = _schema_to_dict(plugin.collection_schema)
        plugin.collection_schema_dict = schema_dict

    if not vector_db or not schema_dict:
        init_logger.error("无法设置向量数据库集合/索引：数据库或 Schema 未初始化。")
        raise RuntimeError("VectorDatabase 或 CollectionSchema 未准备好。")

    collection_name = plugin.collection_name

    # 如果设置了跳过标志且 embedding provider 未就绪，则延迟创建
    if skip_if_not_ready and not getattr(plugin, "_embedding_provider_ready", False):
        init_logger.warning(
            f"Embedding Provider 尚未就绪，跳过集合 '{collection_name}' 的自动创建。"
            f"集合将在首次使用或执行 /memory init 命令时创建。"
        )
        return

    # 验证连接状态
    try:
        init_logger.debug("验证向量数据库连接状态...")

        # 如果尚未连接，尝试建立连接
        if not vector_db.is_connected():
            init_logger.info("向量数据库尚未连接，尝试建立连接...")
            vector_db.connect()

        # 再次验证连接状态
        if not vector_db.is_connected():
            raise ConnectionError("无法建立向量数据库连接")

        init_logger.info("✅ 向量数据库连接状态正常")

    except Exception as e:
        init_logger.error(
            f"向量数据库连接失败: {e}\n提示：请检查数据库服务是否运行和网络连接",
            exc_info=True,
        )
        raise ConnectionError(f"无法连接到向量数据库: {e}") from e

    # 检查集合是否存在
    try:
        has_collection = collection_name in vector_db.list_collections()
    except Exception as e:
        init_logger.error(f"检查集合是否存在时出错: {e}")
        has_collection = False

    if has_collection:
        init_logger.info(f"集合 '{collection_name}' 已存在。")
    else:
        # 如果集合不存在，则创建集合
        init_logger.info(f"未找到集合 '{collection_name}'。正在创建...")

        try:
            vector_db.create_collection(collection_name, schema_dict)
            init_logger.info(f"成功创建集合 '{collection_name}'。")

        except Exception as e:
            init_logger.error(f"创建集合 '{collection_name}' 失败: {e}")
            raise RuntimeError(f"创建向量数据库集合 '{collection_name}' 失败。") from e

    # 对于 Milvus，确保索引存在
    db_type = plugin.config.get("vector_db_type", "chroma").lower()
    if db_type == "milvus":
        manager = getattr(plugin, "milvus_manager", None)
        if manager and not manager.ensure_varchar_field_max_length(
            collection_name,
            "session_id",
            SESSION_ID_MAX_LENGTH,
        ):
            init_logger.warning(
                f"集合 '{collection_name}' 的 session_id 字段无法自动扩容到 "
                f"{SESSION_ID_MAX_LENGTH}。长会话 ID 仍可能写入失败；"
                "请升级 PyMilvus/Milvus 后重载插件，或按故障排查文档迁移集合。"
            )
        ensure_milvus_index(plugin, collection_name)
    elif db_type == "qdrant":
        vector_db.ensure_payload_indexes(collection_name)

    init_logger.info(
        f"集合 '{collection_name}' 已准备就绪。"
        f"采用延迟加载策略，集合将在首次查询或插入时自动加载到内存。"
    )


def setup_milvus_collection_and_index(
    plugin: "Mnemosyne", skip_if_not_ready: bool = False
):
    """
    确保 Milvus 集合和索引存在并已加载（保留用于向后兼容）

    Args:
        plugin: Mnemosyne 插件实例
        skip_if_not_ready: 如果为 True，当 embedding_provider 未就绪时跳过集合创建
    """
    setup_vector_db_collection_and_index(plugin, skip_if_not_ready)


MILVUS_SCALAR_INDEX_FIELDS = ("session_id", "personality_id", "create_time")


def ensure_milvus_index(plugin: "Mnemosyne", collection_name: str):
    """检查向量字段的索引是否存在，如果不存在则创建它。"""
    # 检查是否使用适配器
    use_adapter = plugin.config.get("use_milvus_adapter", False)

    # 获取管理器实例
    manager = None
    if use_adapter and hasattr(plugin, "milvus_adapter"):
        manager = plugin.milvus_adapter._manager  # 适配器内部的管理器
    elif hasattr(plugin, "milvus_manager"):
        manager = plugin.milvus_manager

    if not manager:
        return

    try:
        has_vector_index = False
        # 先检查集合是否存在，避免后续操作出错
        if not manager.has_collection(collection_name):
            init_logger.warning(
                f"尝试为不存在的集合 '{collection_name}' 检查/创建索引，跳过。"
            )
            return

        # 检查向量字段是否有索引
        collection = manager.get_collection(collection_name)
        if collection:
            for index in collection.indexes:
                # 检查索引是否是为我们配置的向量字段创建的
                if index.field_name == VECTOR_FIELD_NAME:
                    # 可选：更严格地检查索引类型和参数是否匹配配置
                    # index_info = index.to_dict() if hasattr(index, 'to_dict') else {}
                    # configured_index_type = plugin.index_params.get('index_type')
                    # actual_index_type = index_info.get('index_type', index_info.get('index_param', {}).get('index_type')) # 兼容不同版本/API
                    # if configured_index_type and actual_index_type and configured_index_type != actual_index_type:
                    #     init_logger.warning(f"集合 '{collection_name}' 字段 '{VECTOR_FIELD_NAME}' 的索引类型 ({actual_index_type}) 与配置 ({configured_index_type}) 不符。")
                    # else:
                    init_logger.info(
                        f"在集合 '{collection_name}' 上检测到字段 '{VECTOR_FIELD_NAME}' 的现有索引。"
                    )
                    has_vector_index = True
                    break  # 找到即可退出循环
        else:
            init_logger.warning(
                f"无法获取集合 '{collection_name}' 的对象来详细验证索引信息。"
            )

        # 如果没有找到向量索引，则尝试创建
        if not has_vector_index:
            init_logger.warning(
                f"集合 '{collection_name}' 的向量字段 '{VECTOR_FIELD_NAME}' 尚未创建索引。正在尝试创建..."
            )
            # 使用配置好的索引参数创建索引
            index_success = manager.create_index(
                collection_name=collection_name,
                field_name=VECTOR_FIELD_NAME,
                index_params=plugin.index_params,
                # index_name=f"{VECTOR_FIELD_NAME}_idx" # 可以指定索引名，可选
                timeout=plugin.config.get(
                    "create_index_timeout", 600
                ),  # 增加创建索引的超时设置
            )
            if not index_success:
                init_logger.error(
                    f"为字段 '{VECTOR_FIELD_NAME}' 创建索引失败。搜索性能将受到严重影响。请检查 Milvus 日志。"
                )
                # 根据需要，可以考虑抛出异常
            else:
                init_logger.info(
                    f"已为字段 '{VECTOR_FIELD_NAME}' 发送索引创建请求。索引将在后台构建。"
                )
                # 创建索引后，可能需要等待其构建完成才能获得最佳性能，但通常可以继续运行
                # 可以考虑添加一个检查索引状态的步骤，或者在首次搜索前强制 load

        for field_name in MILVUS_SCALAR_INDEX_FIELDS:
            index_success = manager.create_index(
                collection_name=collection_name,
                field_name=field_name,
                index_params={"index_type": "INVERTED"},
                timeout=plugin.config.get("create_index_timeout", 600),
            )
            if not index_success:
                init_logger.error(
                    f"为字段 '{field_name}' 创建标量索引失败，过滤与统计查询可能变慢。"
                )

    except Exception as e:
        init_logger.error(f"检查或创建集合 '{collection_name}' 的索引时发生错误: {e}")
        # 决定是否重新抛出异常，这可能会阻止插件启动
        raise


def _migrate_data_if_needed(old_dir: str, new_dir: str):
    """
    如果插件数据曾存储在其他位置，自动将其迁移到新位置(保留旧目录)。

    Args:
        old_dir (str): 旧的数据目录路径
        new_dir (str): 新的数据目录路径
    """
    import shutil
    from pathlib import Path

    old_path = Path(old_dir)
    new_path = Path(new_dir)

    # 如果旧目录存在且新目录不同
    if old_path.exists() and old_path != new_path:
        try:
            # 检查旧目录中是否有数据
            old_files = list(old_path.glob("*"))
            if old_files:
                new_path.mkdir(parents=True, exist_ok=True)
                migrated_count = 0
                skipped_count = 0

                for file in old_files:
                    new_file = new_path / file.name
                    if file.is_file():
                        if not new_file.exists():
                            shutil.copy2(file, new_file)
                            init_logger.info(f"已迁移数据文件: {file.name}")
                            migrated_count += 1
                        else:
                            init_logger.debug(f"跳过已存在的文件: {file.name}")
                            skipped_count += 1
                    elif file.is_dir():
                        if not new_file.exists():
                            shutil.copytree(file, new_file)
                            init_logger.info(f"已迁移数据目录: {file.name}")
                            migrated_count += 1
                        else:
                            init_logger.debug(f"跳过已存在的目录: {file.name}")
                            skipped_count += 1

                init_logger.info(
                    f"数据迁移完成: 迁移 {migrated_count} 项, 跳过 {skipped_count} 项"
                )

                # 迁移成功后，保留旧目录(不删除)
                init_logger.info(f"旧数据目录已保留: {old_dir}")
                # 注释掉删除逻辑，保留旧数据作为备份
                # try:
                #     shutil.rmtree(old_path)
                #     init_logger.info(f"已自动删除旧数据目录: {old_dir}")
                # except Exception as e:
                #     init_logger.warning(f"删除旧目录 '{old_dir}' 失败: {e}，请手动删除")
            else:
                # 旧目录为空，也保留不删除
                init_logger.info(f"旧数据目录为空，已保留: {old_dir}")
                # 注释掉删除空目录的逻辑
                # try:
                #     old_path.rmdir()
                #     init_logger.info(f"已删除空的旧数据目录: {old_dir}")
                # except Exception as e:
                #     init_logger.debug(f"删除空目录失败: {e}")
        except Exception as e:
            init_logger.warning(f"数据迁移失败: {e}，继续使用新位置")


def initialize_components(plugin: "Mnemosyne", plugin_data_dir=None):
    """初始化非 Milvus 的其他组件，如上下文管理器和消息计数器。"""
    init_logger.debug("开始初始化其他核心组件...")
    # 1. 初始化消息计数器和上下文管理器
    try:
        plugin.context_manager = ConversationContextManager(
            max_sessions=plugin.config.get("context_cache_max_sessions", 2048),
            idle_ttl_seconds=plugin.config.get(
                "context_cache_idle_ttl_seconds", 7 * 24 * 60 * 60
            ),
            max_history_messages=plugin.config.get(
                "context_cache_max_messages", 200
            ),
        )

        # 使用传入的 plugin_data_dir，或回退到 StarTools.get_data_dir()
        try:
            if plugin_data_dir is None:
                plugin_data_dir = StarTools.get_data_dir()
                init_logger.debug(f"从 StarTools 获取插件数据目录: {plugin_data_dir}")
            else:
                init_logger.debug(f"使用传入的插件数据目录: {plugin_data_dir}")

            # 检查是否需要迁移旧数据
            # 旧的相对路径：./data/mnemosyne_data
            from pathlib import Path

            old_relative_dir = Path("./data/mnemosyne_data")
            if old_relative_dir.exists() and Path(plugin_data_dir) != old_relative_dir:
                init_logger.warning("检测到旧的数据目录，启动数据迁移...")
                _migrate_data_if_needed(str(old_relative_dir), str(plugin_data_dir))

            plugin.msg_counter = MessageCounter(plugin_data_dir=str(plugin_data_dir))
            init_logger.debug(
                f"使用插件数据目录初始化 MessageCounter: {plugin_data_dir}"
            )
        except RuntimeError as e:
            # 如果获取失败，使用 MessageCounter 的后备机制
            init_logger.warning(
                f"无法获取数据目录，将使用 MessageCounter 的后备方案: {e}"
            )
            plugin.msg_counter = MessageCounter()

        init_logger.info("消息计数器和上下文管理器初始化成功。")
    except Exception as e:
        init_logger.error(f"消息计数器初始化失败:{e}", exc_info=True)
        raise

    # 注: Embedding Provider 已在 main.py 中异步初始化
    # embedding_provider 的初始化是非阻塞的，不会阻止插件启动

    init_logger.debug("其他核心组件初始化完成。")


def check_schema_consistency(
    plugin: "Mnemosyne", collection_name: str, expected_schema: CollectionSchema
):
    """
    检查现有集合的 Schema 是否与预期一致 (简化版，主要检查字段名和类型)。
    记录警告信息，但不阻止插件运行。
    """
    # 检查是否使用适配器
    use_adapter = plugin.config.get("use_milvus_adapter", False)

    # 获取管理器实例
    manager = None
    if use_adapter and hasattr(plugin, "milvus_adapter"):
        manager = plugin.milvus_adapter._manager  # 适配器内部的管理器
    elif hasattr(plugin, "milvus_manager"):
        manager = plugin.milvus_manager

    if not manager or not manager.has_collection(collection_name):
        # init_logger.info(f"集合 '{collection_name}' 不存在，无需检查一致性。")
        return True  # 没有可供比较的现有集合

    try:
        collection = manager.get_collection(collection_name)
        if not collection:
            init_logger.error(f"无法获取集合 '{collection_name}' 以检查 Schema。")
            return False  # 视为不一致

        actual_schema = collection.schema
        expected_fields = {f.name: f for f in expected_schema.fields}
        actual_fields = {f.name: f for f in actual_schema.fields}

        consistent = True
        warnings = []

        # 检查期望的字段是否存在以及基本类型是否匹配
        for name, expected_field in expected_fields.items():
            if name not in actual_fields:
                warnings.append(f"模式警告：配置中期望的字段 '{name}' 在实际集合中缺失")
                consistent = False
                continue  # 跳过对此字段的后续检查

            actual_field = actual_fields[name]
            # 检查数据类型
            if actual_field.dtype != expected_field.dtype:
                # 特别处理向量类型，检查维度
                is_vector_expected = expected_field.dtype in [
                    DataType.FLOAT_VECTOR,
                    DataType.BINARY_VECTOR,
                ]
                is_vector_actual = actual_field.dtype in [
                    DataType.FLOAT_VECTOR,
                    DataType.BINARY_VECTOR,
                ]

                if is_vector_expected and is_vector_actual:
                    expected_dim = expected_field.params.get("dim")
                    actual_dim = actual_field.params.get("dim")
                    if expected_dim != actual_dim:
                        warnings.append(
                            f"模式警告：字段 '{name}' 的向量维度不匹配 (预期 {expected_dim}, 实际 {actual_dim})"
                        )
                        consistent = False
                elif (
                    expected_field.dtype == DataType.VARCHAR
                    and actual_field.dtype == DataType.VARCHAR
                ):
                    # 检查 VARCHAR 的 max_length
                    expected_len = expected_field.params.get("max_length")
                    actual_len = actual_field.params.get("max_length")
                    # 如果实际长度小于预期，可能导致数据截断，发出警告
                    # 如果实际长度大于预期，通常没问题，但也可能提示一下
                    if (
                        expected_len is not None
                        and actual_len is not None
                        and actual_len < expected_len
                    ):
                        warnings.append(
                            f"模式警告：字段 '{name}' 的 VARCHAR 长度不足 (预期 {expected_len}, 实际 {actual_len})"
                        )
                        consistent = False  # 这可能比较严重
                    elif (
                        expected_len is not None
                        and actual_len is not None
                        and actual_len > expected_len
                    ):
                        warnings.append(
                            f"模式提示：字段 '{name}' 的 VARCHAR 长度大于预期 (预期 {expected_len}, 实际 {actual_len})"
                        )
                        # consistent = False # 通常不认为是严重问题
                else:
                    # 其他类型不匹配
                    warnings.append(
                        f"模式警告：字段 '{name}' 的数据类型不匹配 (预期 {expected_field.dtype}, 实际 {actual_field.dtype})"
                    )
                    consistent = False

            # 检查主键属性
            if actual_field.is_primary != expected_field.is_primary:
                warnings.append(f"模式警告：字段 '{name}' 的主键状态不匹配")
                consistent = False
            # 检查 auto_id 属性 (仅当是主键时有意义)
            if (
                expected_field.is_primary
                and actual_field.auto_id != expected_field.auto_id
            ):
                warnings.append(f"模式警告：主键字段 '{name}' 的 AutoID 状态不匹配")
                consistent = False

        # 检查实际集合中是否存在配置中未定义的字段
        for name in actual_fields:
            if name not in expected_fields:
                # 如果允许动态字段，这可能是正常的
                enable_dynamic = getattr(
                    plugin.collection_schema, "enable_dynamic_field", False
                )
                if not enable_dynamic:
                    warnings.append(
                        f"模式警告：发现未在配置中定义的字段 '{name}' (且未启用动态字段)"
                    )
                    # consistent = False # 是否视为不一致取决于策略

        if not consistent:
            warning_message = (
                f"集合 '{collection_name}' 的 Schema 与当前配置存在潜在不一致:\n - "
                + "\n - ".join(warnings)
            )
            warning_message += "\n请检查您的 Milvus 集合结构或插件配置。不一致可能导致运行时错误或数据问题。"
            init_logger.warning(warning_message)
        else:
            init_logger.info(f"集合 '{collection_name}' 的 Schema 与当前配置基本一致。")

        return consistent

    except Exception as e:
        init_logger.error(
            f"检查集合 '{collection_name}' Schema 一致性时发生错误: {e}", exc_info=True
        )
        return False  # 将错误视为不一致
