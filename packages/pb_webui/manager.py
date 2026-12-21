"""原插件路径保留为兼容入口；CLI 直接使用不启动插件的共享模块。"""

import sys

from pallas.console.webui import update_manager

sys.modules[__name__] = update_manager
