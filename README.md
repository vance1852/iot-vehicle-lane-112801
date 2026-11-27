# 新能源货车上牌联检的实车构型与通道接力

fixtures/site.json 保存场地、设备和业务约定。fixtures/shift.ndjson 为合成班次记录，所有人、设备及凭据编号用于室内联调。

## 现场记录

数字均为演练数值，不代表实车管理规则。axle 的 reading_kg 是单次轮组通过原始数据，run 由本趟入口发出，complete 给出通过设备观察到的整个轮位序列。架门的 opening_mm 是已观测的外廓宽高闭区间，门架自检在场内时钟有效。装配改变按编号和实物在位报告，车型资料规定更换影响的证据。
共用车道区段和互斥动作见 lanes。入口 ack 收到分派，passage 表示独立车辆方向读口的真实观测。通行和登记使用各自的用途范围；issued 表示柜台实际签出过的历史记录。

## 本地回放

使用 Python 3.11 或更新版本，程序仅依赖标准库。在仓库根目录运行 `python3 -m unittest -v` 可检查数据与回放连接。运行 `python3 device_feed.py inspect` 查看设备消息数。`python3 device_feed.py serve` 在本机 9060 端口开启 HTTP 服务。可通过 --port、--trace 和 --outbox 调整监听端口、输入记录和发件文件。

设备信封每行包含 cursor、device、event 和 payload。cursor 从 1 开始，表示消息到达顺序；设备自身的时刻、序列和身份保留在 payload。可能晚到的现场消息按样本中的到达顺序回放。

GET /events 的 after 参数是最后读到的 cursor，缺省为 0，limit 在 1 到 250 之间。返回 events 以及可供下次读取的 after。POST /outbox 接收包含 device 和 payload 的 JSON 对象，返回 HTTP 202 表示发件已记入本地文件。实际设备的接收、读回和动作由各设备输入提供。
