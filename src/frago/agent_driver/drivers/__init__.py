"""每 agent 的 driver 模块；import 即触发各 driver 自注册到 registry。"""

from frago.agent_driver.drivers import agy, codex, opencode  # noqa: F401
from frago.ontology.runtime import is_kernel_disabled

if not is_kernel_disabled("claude"):
    from frago.agent_driver.drivers import claude  # noqa: F401

    __all__ = ["agy", "claude", "codex", "opencode"]
else:
    __all__ = ["agy", "codex", "opencode"]
