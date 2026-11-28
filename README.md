# 新能源货车上牌联检的实车构型与通道接力

fixtures/site.json 保存场地、设备和业务约定。fixtures/shift.ndjson 为合成班次记录，所有人、设备及凭据编号用于室内联调。

## 现场记录

数字均为演练数值，不代表实车管理规则。axle 的 reading_kg 是单次轮组通过原始数据，run 由本趟入口发出，complete 给出通过设备观察到的整个轮位序列。架门的 opening_mm 是已观测的外廓宽高闭区间，门架自检在场内时钟有效。装配改变按编号和实物在位报告，车型资料规定更换影响的证据。
共用车道区段和互斥动作见 lanes。入口 ack 收到分派，passage 表示独立车辆方向读口的真实观测。通行和登记使用各自的用途范围；issued 表示柜台实际签出过的历史记录。

## 本地回放

使用 Python 3.11 或更新版本，程序仅依赖标准库。在仓库根目录运行 `python3 -m unittest -v` 可检查数据与回放连接。运行 `python3 device_feed.py inspect` 查看设备消息数。`python3 device_feed.py serve` 在本机 9060 端口开启 HTTP 服务。可通过 --port、--trace 和 --outbox 调整监听端口、输入记录和发件文件。

设备信封每行包含 cursor、device、event 和 payload。cursor 从 1 开始，表示消息到达顺序；设备自身的时刻、序列和身份保留在 payload。可能晚到的现场消息按样本中的到达顺序回放。

GET /events 的 after 参数是最后读到的 cursor，缺省为 0，limit 在 1 到 250 之间。返回 events 以及可供下次读取的 after。POST /outbox 接收包含 device 和 payload 的 JSON 对象，返回 HTTP 202 表示发件已记入本地文件。实际设备的接收、读回和动作由各设备输入提供。

## 检测站应用（inspection.py）

inspection.py 在回放之上实现现场规则，车型、车辆、车道全部取自 fixtures/site.json，导入另一组配置时无需改代码。

* **构型与证据失效**：人工 mount 按版本登记车架码、货箱、轴型、电池；车型资料的 change_invalidates 决定哪种更换使 gross/envelope/axle 哪类证据失效。换箱前在有效区间内测定的轴型证明在未换轴时沿用；单靠台账更新不能复用未经当前构型验证的重量，窗口按待补处理并保留对旧证据的引用。
* **轴秤组合**：同一 run 的 axle 原始读数按 complete 给出的完整轮位顺序求和，不确定度按轮位线性合成，得到含设备误差的闭区间；区间整体低于限值为 pass、整体达到限值为 fail、跨限值为 borderline。只有部分轮位读数的趟次（例如前后轴分两次通过、中途换箱）物化为待补证据，被同版本或更新构型下的完整趟次取代后不再挂账。
* **门架外廓**：opening 必须落在某条 selfcheck 的有效时间窗内才采信其基准；宽度闭区间跨 registration/road 各自阈值时按该用途记 borderline 待补，不跨阈值的用途仍可独立办理。
* **车道接续**：lane 板按 lanes 的共用区段、读头在线状态和通过方向裁决。读头断线时无法证明共用转入段清空，换线请求被拒并记录原因；对向车辆占用共用区段会冲突，明确隔离的路线（如 isolated/portal-b）不受影响。长车道附带门架对向禁入约束。passage 读回逐段释放后方区段，同一车辆的新趟次先释放旧趟次占用。
* **窗口交件**：`case` 查询按受理号分别给出 registration 与 road 两份用途的逐项依据和缺项；registration 额外要求轴型证明。issued 签件固化当时依据，之后构型或车型规则更新只给受累签件追加待复核提示，不改动原依据；不具备核发条件的签件请求被拒绝并记异常。

命令（均在仓库根目录运行）：

* `python3 inspection.py replay`：回放整班消息，打印车辆证据、受理号状态、挂账缺项、车道裁决和补验安排。
* `python3 inspection.py case --case A5`：查询单个受理号两份资料各缺什么。
* `python3 inspection.py follow-up --vin V06`：按车辆当前构型、可复用证据、实地方向和各车道可用性给出补验安排。
* `python3 inspection.py feed --url http://127.0.0.1:9060 --outbox sent.ndjson`：按游标从 device_feed HTTP 服务接续读取；换线裁决通过 POST /outbox 发回。文件回放与 HTTP 回放的最终快照在测试中逐字节比对。

