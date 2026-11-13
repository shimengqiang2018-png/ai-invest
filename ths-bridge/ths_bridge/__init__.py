"""同花顺 Mac 本地桥。

参考 https://github.com/zhuyifang/tonghuasun-agent 的接口形态：本机服务、
随机访问令牌、REST /api/v2 端点。区别在于本桥直接驱动 Mac 版同花顺客户端
（App Store 版 cn.com.10jqka.macstockPro）读取已登录用户的持仓与资金数据，
不依赖 Windows 远航版及其闭源 C# 插件。
"""

__version__ = "0.1.0"
