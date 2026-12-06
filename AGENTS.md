# AGENTS.md

## 溝通與回覆規範
- 一律使用繁體中文與我溝通、說明重構計畫與回報結果。
- 程式碼註解、docstring 與變數命名維持與既有專案一致的風格。

## 技術棧與環境
- 語言 / 框架：Python <3.9.6> / Django <4.2.30>
- 資料庫：<PostgreSQL>
- 虛擬環境與套件管理：<.venv/bin/python>

## 常用驗證指令
- 系統檢查：`venv/bin/python -B manage.py check --settings=core.settings_test`
- 執行測試：`venv/bin/python -B manage.py test booking accounts notifications --settings=core.settings_test --verbosity=2`
- 檢查 Model 異動：`venv/bin/python -B manage.py makemigrations --check --dry-run`

## Django 重構原則
1. **職責分離：** 將複雜商業邏輯從 `views.py` 或 `serializers.py` 抽離至獨立的 `services.py`，保持 View 精簡。
2. **ORM 與效能：** 重構查詢時避免引入 N+1 問題，適當使用 `select_related`、`prefetch_related` 與批次操作（`bulk_create` / `bulk_update`）。
3. **資料一致性：** 涉及多步驟資料庫寫入的邏輯，必須確保包覆在 `transaction.atomic()` 中，不破壞原有的交易邊界。
4. **型別與可讀性：** 優先拆分過長函式、減少深層巢狀（善用 early return），新抽出的函式補上清楚的 Python Type Hints。

## 重構紅線（未經明確同意嚴禁執行）
- **嚴禁**修改既有的 `*/migrations/*.py` 檔案，也不要自行產生或執行新的 migration。
- **嚴禁**讀取、修改或輸出 `.env`、金鑰檔與正式環境設定檔（如 `settings/prod.py`）。
- **嚴禁**變更既有的 API URL 路徑、HTTP 狀態碼、Request/Response JSON 欄位名稱與格式，確保完全向後相容。
- **嚴禁**順手重新排版或修改與本次任務無關的檔案，保持最小 Diff 範圍。
- **嚴禁**自行安裝或升級 `requirements.txt` / `pyproject.toml` 內的第三方套件。

## 執行與回報流程
1. 進行跨檔案或架構層級重構前，先提出分階段計畫，經確認後再修改程式碼。
2. 若目標模組缺乏測試，先補寫鎖定既有行為的單元測試，再開始重構。
3. 每個階段完成後，必須實際執行相關測試與 `manage.py check`，並回報：
   - 異動檔案清單與重構重點
   - 執行的指令與測試通過／失敗的實際結果
   - 任何尚未處理的風險或待確認事項