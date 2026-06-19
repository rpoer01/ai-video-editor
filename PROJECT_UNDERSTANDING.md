# AI Video Studio Pro v4.5 — โครงสร้างโปรเจกต์

โปรเจกต์นี้เป็นระบบตัดต่อวิดีโออัตโนมัติที่ใช้ AI ถอดเสียง (Speech-to-Text) และสร้างซับไทเทิลพร้อมตัดไฮไลท์วิดีโอ รองรับภาษาไทย-อังกฤษ

---

## 1. ระบบหลักของโปรเจกต์

### 1.1 โหมดการทำงานในหน้าเว็บ (Studio Pro) — `main.py`

| ชื่อหน้า/ฟีเจอร์ | URL | คำอธิบาย |
|---|---|---|
| **หน้าเว็บหลัก (Studio Pro)** | `http://127.0.0.1:5000/` | Web UI สไตล์ Glassmorphism สำหรับสร้างวิดีโอ มีฟอร์มครบทุกอย่างในหน้าเดียว |
| **โหมด Subtitles Only** | `form.mode = "subtitles_only"` | ใส่ซับไทเทิลแบบคาราโอเกะลงวิดีโอต้นฉบับ ไม่ตัดต่อ |
| **โหมด Highlights + Subtitles** | `form.mode = "highlights"` | ตัดเฉพาะช่วงสำคัญของวิดีโอ + ใส่ซับไทเทิลคาราโอเกะ |
| **โหมด Advanced Mode** | `/advanced` | ระบบวิเคราะห์วิดีโอหลายคลิป หาช่วงเนื้อหาที่ดีที่สุดตามคำอธิบาย (brief) แล้วตัดต่ออัตโนมัติ |

### 1.2 ส่วนประกอบในหน้าเว็บหลัก (แบ่งตาม Card)

| # | ชื่อ Card (ไทย) | ชื่อ Card (อังกฤษ) | รายละเอียด |
|---|---|---|---|
| 1 | **นำเข้าวิดีโอ (URL/FILE)** | Input Source | เลือกแหล่งที่มา: Online Link (YouTube, TikTok URL) หรือ Local Drive (เลือกไฟล์ในเครื่อง) |
| 2 | **เลือกโหมดการทำงาน** | Mode Selection | ใส่ซับอย่างเดียว (Subtitles Only) หรือ ซับ + ตัดไฮไลท์ (Highlights) |
| 3 | **ปัญญาประดิษฐ์ AI** | AI Configuration | เลือก Engine: AssemblyAI (Cloud API) หรือ Whisper (Local Model), เปิด/ปิด AI Translate, Thai Spacing |
| 4 | **สัดส่วนและเวลา** | Aspect & Time | ตั้งค่า Aspect Ratio (9:16 แนวตั้ง, 16:9 แนวนอน) และความยาวคลิป (5-300 วินาที) |
| 5 | **สไตล์ซับไทเทิล** | Subtitle Style | Vibrant TikTok, Gamer Pro, Minimal Dark, เปลี่ยนฟอนต์ (Kanit Bold/Regular, Prompt Bold), ขนาดตัวอักษร, สีไฮไลท์ |
| 6 | **ตำแหน่งซับไทเทิล** | Subtitle Position | เลือกตำแหน่ง X (แนวนอน) 0.0-1.0, Y (แนวตั้ง) 0.0-1.0 บนหน้าจอ |
| 7 | **แอนิเมชันซับไทเทิล** | Subtitle Animation | Smooth Pop, Slide Fade, Fade Only, None |
| 8 | **ตัวอย่างวิดีโอ (Preview)** | Video Preview | แสดงผลตัวอย่างวิดีโอแบบ Real-time พร้อมซับไทเทิลแบบลากวางตำแหน่งได้ |
| 9 | **สถานะและผลลัพธ์** | Status & Output | แสดงสถานะการทำงาน (Queued → Running → Done/Error), ลิงก์ดาวน์โหลดผลลัพธ์ |

---

## 2. ระบบ Editor (CapCut-Style Editor) — `editor/server/app.py`

### 2.1 ส่วนของหน้า Editor

| ชื่อหน้า | URL | คำอธิบาย |
|---|---|---|
| **หน้า Editor** | `http://127.0.0.1:5001/editor` | ระบบตัดต่อสไตล์ Timeline-first คล้าย CapCut |

### 2.2 ส่วนประกอบในหน้า Editor

| ส่วน | ชื่อ | รายละเอียด |
|---|---|---|
| **A. Topbar** | **แถบด้านบน** | |
| | Brand | "CapCut Style Editor" / "Fast Timeline Editing" โลโก้ C |
| | Project Chip | แสดงชื่อโปรเจกต์ปัจจุบัน |
| | Save / Load / New | บันทึก/โหลด/สร้างใหม่ |
| | Export | ส่งออกวิดีโอ |
| **B. Sidebar (ซ้าย)** | **แถบเมนูด้านข้าง** | |
| | Media (Media) | Media bin — อัปโหลดไฟล์, แสดง asset, ลากลง timeline |
| | Text (Text) | เพิ่มข้อความ Title / Subtitle / Highlight พร้อม preset |
| | Subtitle (Subtitle) | Queue subsystem — เพิ่ม URL หรือไฟล์วิดีโอ ระบบถอดเสียงอัตโนมัติเป็นซับแล้วลง subtitle track |
| | Project (Project) | สถิติโปรเจกต์, เพิ่ม Track ต่างๆ (Video/Audio/Subtitle/Text) |
| **C. Editor Main** | **พื้นที่หลัก** | |
| | Preview Panel | พรีวิววิดีโอแบบ Real-time พร้อมปุ่ม Split / Duplicate / Group / Delete |
| | Transport Controls | Play/Pause, -1s/+1s, Playhead Slider, Timecode |
| | Timeline Panel | Timeline แบบ Multi-track: Video, Overlay, Subtitle, Text, Audio |
| **D. Inspector (ขวา)** | **Properties** | แก้ไขคุณสมบัติคลิปที่เลือก: ชื่อ, ข้อความ, Start/Duration, X/Y %, Size, Opacity, Color, Stroke, Highlight Color, Animation |

### 2.3 Subtitle Queue Subsystem

| ส่วน | รายละเอียด |
|---|---|
| Source Tabs | Online Link (ป้อน URL) หรือ Local Drive (เลือกไฟล์) |
| Queue List | แสดงรายการคลิปที่รอประมวลผล มีสถานะ: pending → processing → done/error |
| Start Queue | ประมวลผลทีละคลิป: ดาวน์โหลด/อัปโหลด → ถอดเสียงด้วย AssemblyAI → สร้าง subtitle clips → ลง subtitle track |
| Clear | ล้างรายการที่ประมวลผลเสร็จแล้ว |

---

## 3. ไฟล์หลักของโปรเจกต์ (Backend Python)

| ไฟล์ | บทบาท |
|---|---|
| `main.py` | Flask Web App หลัก, Route ต่างๆ, ระบบ Job Queue, Caption Engine v2, Web UI |
| `highlight_engine.py` | Core Engine — ตรวจจับไฮไลท์จากคำสำคัญและเสียง, วางแผนตัดต่อ, เรนเดอร์วิดีโอ |
| `highlight_pipeline.py` | Pipeline การตัดไฮไลท์ — เชื่อมต่อ AI Transcription → Highlight Detection → Render |
| `ai_models.py` | จัดการ AI Speech-to-Text: AssemblyAI API + OpenAI Whisper (fallback) |
| `font_manager.py` | จัดการฟอนต์สำหรับ Pillow `ImageFont` |
| `utils.py` | ดาวน์โหลดฟอนต์ Kanit/Prompt, File Dialog (Tkinter) |
| `advanced_video_analyzer.py` | โหมด Advanced — วิเคราะห์วิดีโอหลายคลิป, หาช่วงเนื้อหาที่ตรงกับ brief |
| `process_video_cli.py` | CLI สำหรับใส่ซับไทเทิล |
| `process_highlights_cli.py` | CLI สำหรับตัดไฮไลท์ |
| `check_tools.py` | ตรวจสอบเครื่องมือที่จำเป็น |

## 4. ไฟล์ Editor (Flask + JS)

| ไฟล์ | บทบาท |
|---|---|
| `editor/server/app.py` | Flask API สำหรับ Editor — upload, save/load project, auto subtitle, export |
| `editor/server/services/render_service.py` | Render timeline ที่ประกอบด้วย Video/Audio/Image/Subtitle/Text เป็นไฟล์ MP4 |
| `editor/server/services/subtitle_segmenter.py` | จัดการข้อความหลายภาษา, Tokenize ภาษาไทย, จับกลุ่มคำสำหรับซับไทเทิล |
| `editor/web/index.html` | หน้า HTML ของ Editor (Timeline UI) |
| `editor/web/static/css/editor.css` | สไตล์ CSS ทั้งหมดของ Editor (Dark theme, Timeline, Queue) |
| `editor/web/static/js/app.js` | State management และ Action หลักของ Editor (984 บรรทัด) |
| `editor/web/static/js/timeline.js` | เรนเดอร์ Timeline, Ruler, Clip interactions, Drag & Drop |
| `editor/web/static/js/preview.js` | ซิงค์พรีวิววิดีโอ + แสดงซับไทเทิลแบบ Real-time |
| `editor/web/static/js/api.js` | เรียก API ฝั่ง Editor (upload, save, load, auto subtitle, export, realtime) |
| `editor/web/static/js/styleScale.js` | คำนวณสเกลฟอนต์และ stroke สำหรับ preview |

---

## 5. Routes และ API Endpoints

### 5.1 Main App (`main.py`) — พอร์ต 5000

| Route | Method | คำอธิบาย |
|---|---|---|
| `/` | GET | หน้าเว็บหลัก Studio Pro |
| `/process` | POST | เริ่มประมวลผลวิดีโอ (ซับ + ไฮไลท์) |
| `/advanced` | GET | หน้า Advanced Mode |
| `/process_advanced` | POST | เริ่มประมวลผล Advanced Mode |
| `/job/<job_id>` | GET | ตรวจสอบสถานะ Job (JSON) |
| `/outputs/<path>` | GET | เสิร์ฟไฟล์ผลลัพธ์วิดีโอ |
| `/latest` | GET | ดูลิงก์วิดีโอล่าสุด |
| `/browse` | POST | สั่งเปิด File Dialog ฝั่ง Server |

### 5.2 Editor (`editor/server/app.py`) — พอร์ต 5001

| Route | Method | คำอธิบาย |
|---|---|---|
| `/editor` | GET | หน้า Editor UI |
| `/api/health` | GET | ตรวจสอบสถานะ |
| `/api/realtime/stream` | GET | SSE (Server-Sent Events) สำหรับ real-time sync |
| `/api/media/upload` | POST | อัปโหลดไฟล์ media |
| `/api/media/import-url` | POST | ดาวน์โหลด media จาก URL |
| `/api/project/save` | POST | บันทึกโปรเจกต์เป็น JSON |
| `/api/project/<id>` | GET | โหลดโปรเจกต์ |
| `/api/project/list` | GET | รายชื่อโปรเจกต์ |
| `/api/auto-subtitle` | POST | สร้างซับไทเทิลอัตโนมัติจาก AssemblyAI |
| `/api/export` | POST | Export โปรเจกต์เป็นวิดีโอ MP4 |
| `/editor/exports/<path>` | GET | เสิร์ฟไฟล์ export |
| `/editor/uploads/<path>` | GET | เสิร์ฟไฟล์ที่อัปโหลด |

---

## 6. Keyword Highlight Categories (ภาษาไทย)

| หมวดหมู่ | คำสำคัญ |
|---|---|
| General | สวย, สุดยอด, ดีมาก, ว้าว, โอ้โห |
| Gaming | แตก, ยับ, คม, โหด, เรียบร้อย, เอาว่ะ, มหาเทพ, จังหวะ, เชรด, คิล, Triple Kill, Ace |
| Vlog/Review | น่าสนใจ, แนะนำ, ห้ามพลาด, ดีมาก, ว้าว, ราคา, คุ้ม, ลองดู |
| Business/News | สำคัญ, สรุป, วิเคราะห์, ประเด็น, เติบโต, เป้าหมาย, กำไร, ขาดทุน |
| High Intent (ทุกหมวด) | ห้ามพลาด, โคตร, เดือด, พีค, ช็อก, ตกใจ, เหลือเชื่อ, น่าสนใจ, สำคัญมาก, ไฮไลต์ |

---

## 7. การตั้งค่าและการรัน

```bash
# รัน Main App (Studio Pro)
python main.py
# เปิดที่ http://127.0.0.1:5000

# รัน Editor
python editor/server/app.py
# เปิดที่ http://127.0.0.1:5001/editor

# โหมด CLI
python process_video_cli.py <video_path>
python process_highlights_cli.py <video_path>
```
