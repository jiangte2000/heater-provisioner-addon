# 更新日志

## 1.5.3

- 修复启动时 ModuleNotFoundError: requests：Alpine 的 py3-* 依赖与 /usr/local Python 不共享安装目录；所有依赖统一通过 apk 安装，启动固定使用 /usr/bin/python3。
- 构建时检查 Flask、requests、qrcode、Pillow 导入及 PNG 二维码生成，缺少依赖时直接终止构建。
- 启动使用 exec 与无缓冲日志，保留 1.5.2 配置和设备编号。

## 1.5.2

- 保存前检查 Mosquitto 自定义配置是否启用；Supervisor HTTP/业务错误不再误报成功。
- 区分配置已保存、桥接未应用、本地 MQTT 已提交和云端接收未确认；桥接应用失败时暂停本工具上报，重新保存成功后恢复。
- 按传感器单位转换 Wh/MWh→kWh、kW→W、mA→A、mV→V、华氏/开尔文→摄氏；未知单位或无效数值显示异常并上报 null。
- 保留已存设备编号、实体映射与空 MQTT 密码；增加输入校验、原子保存及保存/上报互斥。
- 启动时桥接文件未改变则不重启 Mosquitto；点击保存仍会应用并请求重启。
- 明确设备编号是应用绑定编号，不是硬件序列号；保留原云端主题格式。
