"""只使用平台显式环境配置，关闭 FastMCP 默认的工作目录 dotenv 探测。"""
import os

os.environ["FASTMCP_ENV_FILE"] = os.devnull
