# 热水器配置工具

用于 Home Assistant OS/Supervisor 的热水器传感器映射、应用设备编号和绑定二维码配置。

## 更新

在 HA 的应用商店检查仓库更新，将二维码生成器升级到 **1.5.2**。保留原应用安装与 /data 卷，应用会继续使用已保存的编号和实体；不要为了更新而卸载应用。

## Mosquitto 前置配置

在 Mosquitto broker 的配置中确认以下设置，并保存、重启 Mosquitto：

```yaml
customize:
  active: true
  folder: mosquitto
```

工具只检查这些设置，不自动修改共享 Mosquitto 的选项。在工具中点击保存会写入 /share/mosquitto/thingsboard_bridge.conf，并请求重启 Mosquitto。启动时文件内容未变化则不重复请求重启。

## 状态含义

- “已保存”仅表示 /data 配置文件已保存；若后续桥接应用失败，页面会明确提示，暂停本工具上报。排除问题后重新保存即可。
- “接受重启请求”不代表远端 MQTT 已连接。
- “已提交本地 MQTT”仅指 HA mqtt.publish 调用成功，不能证明云端已收到或已入库。当前版本没有云端回执，因此始终标明云端接收未确认。
- 传感器为空时该读数停用；指定的实体不存在、状态不可用或单位缺失时，页面显示原因，上报值为 null。

设备 SN 是应用分配的绑定编号，不是读取主机硬件序列号。升级不会替换有效的现存编号。随机换码仅修改页面草稿，需要手动保存。

保留原主题映射：本地 aws/out/telemetry → 远端 devices/<SN>/aws/out/telemetry；远端 devices/<SN>/aws/in/config → 本地 aws/in/config。云端必须订阅匹配主题。当前代码不执行收到的配置或远程开关指令。

本工具不会停用已有 HA 上报自动化；请避免两个上报器重复采集。现有 MQTT 传输及云端认证方式不在本次升级中改变。

## 测试

```sh
python -m pip install flask requests qrcode pillow pytest
python -m pytest -q
```

测试使用临时目录与模拟网络，不读取 HA 凭据，不连接真实 MQTT 或热水器。

参考：[Mosquitto 自定义配置](https://github.com/home-assistant/addons/blob/master/mosquitto/DOCS.md)、[Mosquitto 主题映射](https://mosquitto.org/man/mosquitto-conf-5.html)。
