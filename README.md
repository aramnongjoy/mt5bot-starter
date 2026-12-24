# mt5bot-starter

บอทเทรด Forex บน MetaTrader 5 แบ่งเป็นสองส่วน:
- **Python** คำนวณกลยุทธ์
- **Expert Advisor (EA)** ใน MT5 ส่งออเดอร์จริง

ทั้งสองส่วนคุยกันผ่านไฟล์ JSON มี backtest ที่จำลองการทำงานแบบเดียวกับตอนรันจริง และแจ้งเตือนผ่าน LINE

> ⚠️ **คำเตือน:** การเทรดมีความเสี่ยงสูงและอาจขาดทุนทั้งหมด ผล backtest ไม่ได้รับประกันผลในอนาคต
> ควรทดสอบในโหมด dry run หรือบนบัญชีเดโมก่อนใช้กับเงินจริงทุกครั้ง

---

## สารบัญ
- [ภาพรวม](#ภาพรวม)
- [กลยุทธ์](#กลยุทธ์)
- [สิ่งที่ต้องมี](#สิ่งที่ต้องมี)
- [การติดตั้ง](#การติดตั้ง)
- [การตั้งค่า](#การตั้งค่า)
- [การใช้งาน](#การใช้งาน)
- [การแจ้งเตือน LINE](#การแจ้งเตือน-line)
- [โครงสร้างโปรเจกต์](#โครงสร้างโปรเจกต์)
- [แก้ปัญหาที่พบบ่อย](#แก้ปัญหาที่พบบ่อย)

---

## ภาพรวม

```
┌──────────────────────┐   ราคา / บัญชี    ┌────────────────────┐
│  Python              │ ◄──────────────── │  MetaTrader 5      │
│  scripts/run_live.py │  (MetaTrader5 lib)│  terminal          │
│                      │                   │                    │
│  คำนวณกลยุทธ์          │   ไฟล์คำสั่ง JSON  │  PyBridgeEA (EA)   │
│  → ส่งสัญญาณ          │ ────────────────► │  → ตรวจความปลอดภัย  │
│                      │ ◄──────────────── │  → ส่งออเดอร์        │
│  แจ้งเตือน LINE        │   ไฟล์ตอบกลับ      │                    │
└──────────────────────┘                   └────────────────────┘
```

- **Python** อ่านราคาผ่านไลบรารี `MetaTrader5` คำนวณสัญญาณเมื่อแท่งเทียนปิด แล้วเขียนคำสั่งลงโฟลเดอร์ `Common\Files\mt5bot\to_ea\` ของ MT5
- **EA** อ่านคำสั่งทุก 0.5 วินาที ตรวจเงื่อนไขความปลอดภัย แล้วส่งออเดอร์
  - เงื่อนไขที่ตรวจ: AutoTrading, lot สูงสุด, จำนวนออเดอร์, margin, spread และขาดทุนต่อวัน
  - EA ไม่ยอมเปิดออเดอร์ที่ไม่มี Stop Loss
- **Python และ MT5 ต้องอยู่บนเครื่องเดียวกัน** และต้องเป็น Windows ถ้าจะรันตลอด 24 ชั่วโมง ให้ใช้ Windows VPS
- **แต่ละกลยุทธ์มี magic number ของตัวเอง** จึงรันหลายกลยุทธ์บนคู่เงินเดียวกันได้โดยออเดอร์ไม่ปนกัน

---

## กลยุทธ์

ค่าตั้งปัจจุบันใน `config/strategy.yaml`:
- **สองกลยุทธ์รันพร้อมกัน** บน **H4**
- **คู่เงิน:** EURUSDc, GBPUSDc, USDJPYc, AUDUSDc
- **ความเสี่ยง:** กลยุทธ์ละ 0.20% ต่อเทรด
- **ออเดอร์:** เปิดพร้อมกันได้สูงสุด 8 ออเดอร์ทั้งบัญชี

### 1. Trend — EMA Cross (`trend_ema_cross`, magic 20260101)
| | เงื่อนไข |
|---|---|
| **เข้า Buy** | EMA20 ตัดขึ้นเหนือ EMA60 · ราคาปิดเหนือ EMA200 · แท่ง D1 ที่ปิดแล้วล่าสุดอยู่เหนือ EMA50 ของ D1 · ADX(14) ≥ 18 · ATR อยู่ระหว่าง 0.6–2.5 เท่าของค่ากลาง · spread ไม่เกิน 2 เท่าของค่ากลาง |
| **เข้า Sell** | เงื่อนไขกลับด้าน |
| **ออก** | SL 3×ATR · TP 6×ATR · หรือ EMA20/60 ตัดกลับ |

### 2. SMC — Liquidity Sweep (`smc`, magic 20260102)
| | เงื่อนไข |
|---|---|
| **เข้า Buy** | ราคากวาดใต้ swing low (fractal 4 แท่ง) แล้วปิดกลับขึ้นมา จากนั้นภายใน 20 แท่งต้องมีแท่งปิดเหนือ high ระหว่าง swing กับแท่ง sweep (CHoCH) |
| **เข้า Sell** | เงื่อนไขกลับด้าน |
| **ออก** | SL ใต้จุดต่ำสุดของ sweep ลงไป 0.2×ATR (ระยะ 0.5–4×ATR) · TP = 3 เท่าของระยะ SL |

### กฎร่วม
- **เข้าตอนเปิดแท่งถัดไป** และเข้าเฉพาะแท่งที่สัญญาณเพิ่งเกิดขึ้น ถ้าเริ่มรันบอทระหว่างที่กลยุทธ์ถือออเดอร์อยู่แล้ว จะรอสัญญาณใหม่
- **ขนาด lot** คำนวณจาก % ความเสี่ยงและระยะ SL และไม่เกิน 0.5 lot ต่อคำสั่ง
- **ขาดทุนต่อวัน:** ถ้าขาดทุนถึง 3% ภายในวัน (UTC) จะปิดทุกออเดอร์และหยุดเปิดใหม่จนถึงวันถัดไป

### ผล backtest (26 ก.ค. 2024 – 23 ธ.ค. 2026, บัญชี cent ทุน 10,000)
| | ผลตอบแทน | Max DD | Sharpe | PF | เทรด |
|---|---|---|---|---|---|
| Trend อย่างเดียว | +4.14% | −1.30% | 1.26 | 1.63 | 85 |
| SMC อย่างเดียว | +5.83% | −1.35% | 1.23 | 1.61 | 90 |
| **รวมสองกลยุทธ์** | **+10.40%** | −1.78% | **1.77** | 1.69 | 164 |

ข้อควรระวัง:
- ข้อมูลยังสั้น ไม่ถึง 2.5 ปี
- ค่าตั้งของ SMC เลือกมาจากแบบที่ดีที่สุดในหลายแบบที่ทดสอบ ผลจริงน่าจะต่ำกว่าในตาราง

---

## สิ่งที่ต้องมี
- **Windows 10/11** หรือ Windows Server เพราะไลบรารี `MetaTrader5` ใช้ได้บน Windows เท่านั้น
- **MetaTrader 5** ที่ล็อกอินบัญชีไว้ ทดสอบกับ Exness แบบบัญชี cent (สัญลักษณ์ลงท้ายด้วย `c`)
- **Python 3.10 ขึ้นไป** (พัฒนาบน 3.12)
- **Git** (ไม่บังคับ)
- **LINE Messaging API channel** (ไม่บังคับ) สำหรับการแจ้งเตือน

---

## การติดตั้ง

### 1. ดาวน์โหลดโปรเจกต์
```powershell
git clone https://github.com/aramnongjoy/mt5bot-starter.git
cd mt5bot-starter
```

### 2. ติดตั้งไลบรารี Python
```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### 3. ตั้งค่าบัญชีใน `.env`
```powershell
copy .env.example .env
```
แล้วเปิด `.env` เพื่อกรอกค่า:
```ini
MT5_LOGIN=12345678
MT5_PASSWORD=รหัสผ่านบัญชีเทรด
MT5_SERVER=Exness-MT5Real20
MT5_PATH=C:\Program Files\MetaTrader 5\terminal64.exe

# บัญชีจริงต้องใส่ค่านี้ตรงตัว ไม่อย่างนั้นบอทจะไม่ยอมเชื่อมต่อ (บัญชีเดโมไม่ต้องใส่)
MT5BOT_ALLOW_LIVE=yes-i-am-sure
```
> ห้าม commit ไฟล์ `.env` เพราะมีรหัสผ่าน ไฟล์นี้อยู่ใน `.gitignore` แล้ว

### 4. ติดตั้ง EA ใน MT5
1. ใน MT5 ไปที่ **File → Open Data Folder** แล้วเข้าโฟลเดอร์ `MQL5\Experts\`
2. คัดลอก `mql5/Experts/PyBridgeEA.mq5` จากโปรเจกต์ไปวางในโฟลเดอร์นั้น
3. เปิดไฟล์ใน **MetaEditor** (กด F4 ใน MT5) แล้วกด **Compile** (F7) ต้องได้ 0 errors
   หรือคอมไพล์จาก command line:
   ```powershell
   & "C:\Program Files\MetaTrader 5\MetaEditor64.exe" /compile:"<Data Folder>\MQL5\Experts\PyBridgeEA.mq5"
   ```
4. ใน MT5 เปิดกราฟ **เพียงกราฟเดียว** เช่น EURUSDc H4 แล้วลาก PyBridgeEA จาก Navigator ไปวาง
   - **แท็บ Common:** ติ๊ก *Allow Algo Trading*
   - **แท็บ Inputs:**

     | Input | ค่า | ความหมาย |
     |---|---|---|
     | `InpDryRun` | **true** (ตอนเริ่ม) | `true` = ไม่ส่งออเดอร์จริง แค่บันทึก log |
     | `InpMaxPositions` | **8** | จำนวนออเดอร์สูงสุดทั้งบัญชี ควรตรงกับ `max_positions` ใน yaml |
     | `InpMagic` | 20260101 | magic เริ่มต้น ต้องตรงกับ `execution.magic` |
     | `InpMagicCount` | 10 | EA ถือว่า magic 20260101–20260110 เป็นของบอท |
     | `InpMaxLotPerOrder` | 0.50 | lot สูงสุดต่อคำสั่ง |
     | `InpMaxDailyLossPct` | 3.0 | ขาดทุนต่อวันถึงเท่านี้ EA จะปิดทุกออเดอร์ |
5. เปิดปุ่ม **Algo Trading** บนแถบเครื่องมือ MT5 ให้เป็นสีเขียว
6. ในแท็บ **Experts** ต้องเห็นข้อความ `PyBridgeEA ready on EURUSDc, magic=20260101, dry_run=YES`

> EA ตัวเดียวส่งออเดอร์ได้ทุกคู่เงิน ถ้าติดหลายกราฟ คำสั่งเดียวกันอาจถูกส่งซ้ำ

### 5. ตรวจระบบ
```powershell
python scripts/doctor.py
```
สคริปต์นี้ตรวจการเชื่อมต่อ MT5 บัญชี ข้อมูลคู่เงิน และโฟลเดอร์สื่อสารกับ EA ต้องไม่มีบรรทัด ERROR

---

## การตั้งค่า

ค่าทั้งหมดอยู่ใน `config/strategy.yaml`

### เลือกกลยุทธ์
```yaml
strategies:
  - name: trend_ema_cross
    risk_per_trade_pct: 0.20
    magic_offset: 0           # magic = execution.magic + 0
  - name: smc
    risk_per_trade_pct: 0.20
    magic_offset: 1           # magic = execution.magic + 1
```
- **รันกลยุทธ์เดียว:** ลบรายการให้เหลือรายการเดียว หรือลบ `strategies:` ทั้งหมดแล้วใส่ `strategy: trend_ema_cross`
- **แต่ละกลยุทธ์ตั้งได้แยกกัน:** `risk_per_trade_pct`, `magic_offset` และ `timeframe`

### ค่าตั้งอื่น ๆ
| หมวด | ใช้ทำอะไร |
|---|---|
| `symbols` | คู่เงินที่เทรด ต้องตรงกับชื่อใน MT5 ของ broker |
| `timeframe` | timeframe หลัก (H4) |
| `indicators`, `filters` | ค่าตั้งของกลยุทธ์ Trend (EMA, ADX, ATR, ตัวกรอง D1) |
| `smc` | ค่าตั้งของกลยุทธ์ SMC (`entry_mode`: `sweep` หรือ `retest`, `zone_type`: `ob` หรือ `fvg` ฯลฯ) |
| `risk` | `max_positions`, `max_lot_per_order`, `daily_loss_limit_pct` |
| `costs` | spread, ค่าคอมมิชชัน และ swap ที่ใช้ใน backtest |
| `execution` | `magic` (magic เริ่มต้น), `poll_seconds`, `bars_to_load` |

> สวิตช์ที่ตัดสินว่าจะส่งออเดอร์จริงหรือไม่คือ **`InpDryRun` ใน EA**
> ค่า `execution.dry_run` ใน yaml ใช้แค่แสดงใน log

---

## การใช้งาน

### Backtest
```powershell
python scripts/run_backtest.py                        # ทุกกลยุทธ์ใน yaml, ย้อนหลัง 3 ปี
python scripts/run_backtest.py --strategies smc       # เฉพาะบางกลยุทธ์
python scripts/run_backtest.py --symbols EURUSDc --years 2 --equity 5000
python scripts/run_backtest.py --lots 0.01            # lot คงที่ แทนการคำนวณจาก % ความเสี่ยง
```
- ข้อมูลราคาจะถูกดาวน์โหลดจาก MT5 และเก็บไว้ใน `data/` ให้อัตโนมัติ
- **ผลลัพธ์ที่ได้:**
  - รายงานบนหน้าจอ: ผลรวม เหตุผลที่ออก ผลแยกตามกลยุทธ์และคู่เงิน
  - `backtest_trades.csv`: รายการเทรด
  - `backtest.png`: กราฟ equity และ drawdown
- backtest จำลองการทำงานแบบเดียวกับตอนรันจริง: เข้าตอนเปิดแท่งถัดไป ใช้ราคา bid/ask, SL/TP ภายในแท่ง คิด swap คำนวณ lot ตามความเสี่ยง จำกัดขาดทุนต่อวัน และจำกัดจำนวนออเดอร์

ถ้าต้องการโหลดข้อมูลเพิ่มเอง:
```powershell
python scripts/download.py --symbol EURUSDc --timeframe H4 --years 3
```

### ทดสอบการส่งคำสั่งถึง EA
```powershell
python scripts/send_test_signal.py --symbol EURUSDc --side buy --volume 0.01
```
ในแท็บ Experts ของ MT5 ต้องเห็นว่า EA ได้รับคำสั่ง ถ้า `InpDryRun=true` จะเห็น `DRY RUN: would buy ...`

### รันบอท
```powershell
python scripts/run_live.py
```
- **ทำงานอย่างไร:** ทุก 5 วินาทีบอทดึงราคาและคำนวณสัญญาณ แต่จะตัดสินใจเฉพาะเมื่อแท่ง H4 ปิด คือประมาณทุก 4 ชั่วโมง
- **หยุดบอท:** กด **Ctrl+C**
- **log:** อยู่ใน `logs/live.log` และในแท็บ Experts ของ MT5
- **สถานะ:** แต่ละคู่เงินและกลยุทธ์บันทึกไว้ใน `state/` เช่น `EURUSDc_H4_smc.json` เพื่อให้รันต่อได้หลังรีสตาร์ท

### ขั้นตอนก่อนเทรดจริง
1. รันด้วย `InpDryRun=true` อย่างน้อย 1–2 สัปดาห์ แล้วเทียบ log กับ backtest ทั้งเวลาเข้า ขนาด lot และระยะ SL/TP
2. หยุด `run_live.py` แล้ว **ลบไฟล์ทั้งหมดใน `state/`** เพราะตอน dry run บอทบันทึกว่าถือออเดอร์อยู่ ทั้งที่ไม่มีออเดอร์จริง
3. ใน EA ตั้ง `InpDryRun = false`
4. รัน `python scripts/run_live.py` อีกครั้ง และติดตามช่วงแรกอย่างใกล้ชิด

> **ห้ามรันบอทพร้อมกันสองเครื่อง** ในบัญชีเดียวกัน เพราะจะส่งออเดอร์ซ้ำ

---

## การแจ้งเตือน LINE

ตั้งค่าใน `.env`:
```ini
LINE_CHANNEL_ACCESS_TOKEN=...   # Channel access token จาก LINE Developers (Messaging API)
LINE_USER_ID=...                # user id (U...) หรือ group id ที่จะรับข้อความ
LINE_NOTIFY=on                  # off = ปิดการแจ้งเตือน
LINE_NOTIFY_DRY_RUN=on          # off = ไม่แจ้ง dry run และคำสั่งที่ EA ปฏิเสธ
```

| เหตุการณ์ | ข้อความ |
|---|---|
| เปิดออเดอร์ | 🟢 คู่เงิน ทิศทาง lot กลยุทธ์ ราคา SL/TP |
| ปิดออเดอร์ | ✅/🔴 เหตุผล (ชน SL, ชน TP, บอทสั่งปิด, ปิดเอง) ราคาเข้า → ออก กำไร/ขาดทุน เวลาที่ถือ |
| Dry run / EA ปฏิเสธคำสั่ง | 🧪 / ⚠️ |
| ขาดทุนถึงเกณฑ์ต่อวัน | ⛔ |
| บอทเริ่มหรือหยุดทำงาน | ▶️ / ⏹ |

- **ตรวจจากออเดอร์ใน MT5 โดยตรง** จึงจับได้ทั้งการปิดจาก SL/TP ที่ broker และการปิดเอง
- **แจ้งเฉพาะออเดอร์ที่มี magic ของบอท**
- **ถ้า LINE ล่มหรือเน็ตหลุด** บอทจะบันทึกลง log แล้วเทรดต่อตามปกติ

---

## โครงสร้างโปรเจกต์
```
config/
  settings.py              path ต่าง ๆ และการอ่าน .env
  strategy.yaml            ค่าตั้งกลยุทธ์ ความเสี่ยง และต้นทุน
  strategy_h1_original.yaml  ค่าตั้ง H1 รุ่นแรก (เก็บไว้อ้างอิง)
mt5bot/
  strategy.py              TrendStrategy, SmcStrategy, strategy_slots()
  indicators.py            EMA, ATR, ADX
  risk.py                  คำนวณขนาด lot จาก % ความเสี่ยง
  runner.py                Runner และ MultiRunner (ลูปตอนรันจริง)
  backtest.py              engine ที่จำลองการทำงานของ runner
  bridge.py                ส่งและรับไฟล์ JSON กับ EA
  market_data.py           ดึงราคา, SymbolSpec, cache ข้อมูล
  connection.py            เชื่อมต่อ MT5 และตรวจความพร้อม
  notify.py                แจ้งเตือน LINE และติดตามออเดอร์
  logging_setup.py
scripts/
  doctor.py                ตรวจระบบ
  download.py              ดาวน์โหลดข้อมูลราคา
  run_backtest.py          backtest
  run_live.py              รันบอท
  send_test_signal.py      ส่งคำสั่งทดสอบถึง EA
mql5/Experts/
  PyBridgeEA.mq5           ซอร์สโค้ด EA (คัดลอกไปไว้ใน MT5 แล้วคอมไพล์)
data/  logs/  state/       สร้างขึ้นตอนรัน ไม่ถูก commit
```

---

## แก้ปัญหาที่พบบ่อย

| อาการ | สาเหตุ / วิธีแก้ |
|---|---|
| `missing environment variables` | ยังไม่ได้สร้าง `.env` หรือกรอก `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER` ไม่ครบ |
| `account ... is LIVE` | บัญชีจริงต้องตั้ง `MT5BOT_ALLOW_LIVE=yes-i-am-sure` ใน `.env` |
| doctor แจ้งว่า `value/point` เป็น 0 | MT5 ยังโหลดข้อมูลคู่เงินไม่ครบ เช่น ระหว่างอัปเดตโปรแกรม ให้รอ MT5 พร้อม เปิดกราฟคู่นั้นสักครั้ง แล้วรัน doctor ใหม่ |
| EA ไม่ตอบสนอง หรือไม่มี log ใน Experts | EA ยังไม่ได้ติดกราฟ, ไม่ได้ติ๊ก Allow Algo Trading หรือปุ่ม Algo Trading ไม่เป็นสีเขียว |
| EA ตอบ `position limit reached` | `InpMaxPositions` ใน EA น้อยกว่า `max_positions` ใน yaml |
| EA ตอบ `magic ... outside` | `execution.magic` ใน yaml กับ `InpMagic` ใน EA ไม่ตรงกัน หรือ `magic_offset` เกิน `InpMagicCount` |
| log แสดง `signal ... already running, waiting for a fresh entry` | เป็นพฤติกรรมปกติ บอทเริ่มรันกลางเทรนด์จึงรอสัญญาณใหม่ |
| ไม่ได้รับ LINE | ตรวจ token และ user id ใน `.env` และดู `logs/live.log` ว่ามี `LINE push failed` หรือไม่ (ผู้รับต้องเพิ่ม LINE OA เป็นเพื่อนก่อน) |
| ชื่อคู่เงินไม่ถูกต้อง | แต่ละ broker ตั้งชื่อต่างกัน เช่น `EURUSD`, `EURUSDm`, `EURUSDc` ให้แก้ `symbols` ใน yaml ให้ตรงกับ Market Watch |
