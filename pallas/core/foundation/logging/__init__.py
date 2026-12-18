"""与 NoneBot / loguru 衔接的日志集成。"""

from .bridge import (
    apply_stdlib_logging_channel_prefix,
    command_traffic_ctx,
    configure_quiet_library_loggers,
    format_repo_console_log,
    format_repo_file_log,
    install_repo_console_log_format,
    install_startup_log_noise_patcher,
    is_matcher_lifecycle_noise,
    reapply_runtime_log_level,
    register_repo_file_sink,
    resolve_repo_log_level,
)
from .event_log import (
    compact_group_message_log,
    compact_inbound_event_log,
    compact_private_message_log,
    inbound_event_log_as_debug,
)
from .task_errors import clear_task_errors, read_task_errors, record_task_error
from .throttle import log_rate_limited

__all__ = [
    "clear_task_errors",
    "read_task_errors",
    "record_task_error",
    "apply_stdlib_logging_channel_prefix",
    "command_traffic_ctx",
    "compact_group_message_log",
    "compact_inbound_event_log",
    "compact_private_message_log",
    "configure_quiet_library_loggers",
    "format_repo_console_log",
    "format_repo_file_log",
    "inbound_event_log_as_debug",
    "install_repo_console_log_format",
    "install_startup_log_noise_patcher",
    "is_matcher_lifecycle_noise",
    "log_rate_limited",
    "reapply_runtime_log_level",
    "register_repo_file_sink",
    "resolve_repo_log_level",
]
