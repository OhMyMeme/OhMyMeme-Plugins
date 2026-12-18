from .plugin import Assistant


# 每个 worker 独立创建实例。
def create_plugin():
    return Assistant()
