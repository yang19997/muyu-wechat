"""WeChat Brand Monitor 包入口。

当前唯一活跃入口是 ``python -m src.wechat_monitor.cli``。包初始化阶段不再
导出或加载旧白名单、旧标题过滤和旧 Hermes 拼装模块，避免废弃方案重新
进入 Discovery 主流程。
"""

__all__: tuple[str, ...] = ()
