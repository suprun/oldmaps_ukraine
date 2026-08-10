# Автоматичне оновлення OldMaps GPKG, overview tiles і Supabase

Файл лежить у корені проєкту, бо каталог `update/` ігнорується Git-ом.

Цей документ описує робочий pipeline для періодичного запуску парсера OldMaps.

Основний скрипт:

```powershell
python update\auto_update_oldmaps.py
```

Він:

- читає локації з сайту `oldmaps.com.ua`;
- витягує шари зі сторінок локацій;
- порівнює live-дані з `data\oldmaps.gpkg`;
- додає нові локації/шари;
- оновлює змінені записи;
- зберігає наявні `bounds_json` і `overview_tile_url`;
- за потреби сканує відсутні межі тайлів;
- може генерувати overview tiles нижчих zoom-рівнів для надвеликих карт;
- може завантажувати overview tiles на Railway Object Storage (Bucket);
- може публікувати versioned GPKG і JSON manifest на Railway Object Storage.

## Передумови

Запускати з кореня репозиторію:

```powershell
cd E:\onedrive\pyqgis\oldmaps
```

Потрібні файли:

```text
data\oldmaps.gpkg
RAILWAY.ENV
```

`RAILWAY.ENV` використовується тільки для upload. Не виводити його в лог і не комітити.

## Рекомендована повна команда

Повний автоматичний запуск без видалення зниклих шарів:

```powershell
python update\auto_update_oldmaps.py --overview-existing-missing --upload-overview --upload-gpkg
```

Це рекомендований варіант для регулярного запуску.

Він:

- оновить `data\oldmaps.gpkg`;
- створить backup у `C:\tmp`;
- досканує bounds для нових/змінених шарів;
- згенерує відсутні overview tiles для надвеликих карт;
- завантажить overview tiles на Railway Bucket;
- створить versioned GPKG у `upload\versions`;
- створить manifest `upload\versions\oldmaps.json`;
- завантажить versioned GPKG і manifest на Railway Bucket.

## Dry-run перед запуском

Перевірити зміни без запису в GPKG, без генерації тайлів і без upload:

```powershell
python update\auto_update_oldmaps.py --dry-run --skip-bounds --skip-overview
```

Зберегти JSON-звіт:

```powershell
python update\auto_update_oldmaps.py --dry-run --skip-bounds --skip-overview --report-json C:\tmp\oldmaps_auto_dry_run.json
```

Очікувані поля у звіті:

```json
{
  "live_pages": 44,
  "live_layers": 504,
  "extract_errors": [],
  "new_layers_count": 0,
  "changed_layers_count": 0,
  "removed_layers_count": 1,
  "bounds_targets_count": 0
}
```

Якщо `extract_errors` не порожній, автоматичний pruning не виконується.

## Запуск тільки оновлення GPKG

Оновити GPKG без overview generation і без Supabase upload:

```powershell
python update\auto_update_oldmaps.py --skip-overview
```

Корисно для локальної перевірки.

## Bounds scanning

За замовчуванням parser сканує bounds на zoom-рівнях:

```text
13,14
```

Дефолтні параметри:

```text
--scan-zooms 13,14
--seed-radius 16
--max-requests 20000
--workers 16
--timeout 6
```

Примусово пересканувати шари, у яких досі немає `bounds_json`:

```powershell
python update\auto_update_oldmaps.py --scan-existing-missing-bounds --skip-overview
```

Збільшити бюджет пошуку:

```powershell
python update\auto_update_oldmaps.py --scan-existing-missing-bounds --skip-overview --max-requests 50000 --seed-radius 25
```

Обмежити кількість bounds target-ів за один запуск:

```powershell
python update\auto_update_oldmaps.py --scan-existing-missing-bounds --skip-overview --max-bounds-targets 3
```

Для одного zoom-рівня, старий сумісний режим:

```powershell
python update\auto_update_oldmaps.py --scan-zoom 14 --skip-overview
```

## Overview tiles для надвеликих карт

Overview tiles генеруються в:

```text
generated_server_tiles\
```

Дефолтний поріг площі:

```text
--overview-min-area 10000
```

Дефолтні zoom-рівні генерації:

```text
--overview-min-zoom 8
--overview-max-zoom 12
```

Згенерувати відсутні overview tiles без upload:

```powershell
python update\auto_update_oldmaps.py --overview-existing-missing
```

Згенерувати й завантажити overview tiles:

```powershell
python update\auto_update_oldmaps.py --overview-existing-missing --upload-overview
```

Примусово перегенерувати overview tiles:

```powershell
python update\auto_update_oldmaps.py --overview-existing-missing --force-overview
```

Обмежити кількість overview target-ів:

```powershell
python update\auto_update_oldmaps.py --overview-existing-missing --max-overview-targets 1
```

## Окремий запуск для відсутніх overview tiles

Скрипт:

```powershell
python update\generate_missing_overview_tiles.py
```

Dry-run:

```powershell
python update\generate_missing_overview_tiles.py --dry-run
```

Згенерувати й upload-нути тільки відсутні overview tiles:

```powershell
python update\generate_missing_overview_tiles.py --upload
```

Обробити конкретний tile URL:

```powershell
python update\generate_missing_overview_tiles.py --force --upload --tile-url "https://s.oldmaps.dp.ua/maps/fonmig/Z{z}/{y}/{x}.png"
```

## Versioned GPKG release

Поточний GPKG публікується не як один перезаписуваний файл, а як versioned release:

```text
upload\versions\oldmaps_<file_version>.gpkg
upload\versions\oldmaps.json
```

На Supabase:

```text
versions/oldmaps_<file_version>.gpkg
versions/oldmaps.json
```

`file_version` береться з таблиці `metadata` у `data\oldmaps.gpkg`.

Приклад manifest:

```json
{
  "schema": 1,
  "file_version": "202608030",
  "version_date": "2026-08-03",
  "updated_at": "2026-08-03T19:45:55.413970Z",
  "gpkg": {
    "key": "versions/oldmaps_202608030.gpkg",
    "url": "https://aksdhgaczyemtajagiwb.supabase.co/storage/v1/object/public/oldmaps/versions/oldmaps_202608030.gpkg",
    "filename": "oldmaps_202608030.gpkg",
    "size": 937984,
    "sha256": "..."
  }
}
```

Окремо створити versioned GPKG і manifest без upload:

```powershell
python update\publish_gpkg_release.py
```

Dry-run:

```powershell
python update\publish_gpkg_release.py --dry-run
```

Створити й завантажити GPKG release на Supabase:

```powershell
python update\publish_gpkg_release.py --upload
```

У повному auto pipeline достатньо прапорця:

```powershell
--upload-gpkg
```

Він автоматично вмикає `--publish-gpkg`.

## Pruning зниклих шарів

За замовчуванням parser не видаляє з GPKG шари, яких більше немає на сайті.

Це безпечна поведінка для регулярного запуску, бо тимчасовий збій сайту не призведе до втрати даних.

Щоб привести GPKG строго до стану сайту:

```powershell
python update\auto_update_oldmaps.py --prune-missing --overview-existing-missing --upload-overview --upload-gpkg
```

Перед pruning бажано зробити dry-run:

```powershell
python update\auto_update_oldmaps.py --dry-run --skip-bounds --skip-overview
```

Якщо під час extraction є помилки, `--prune-missing` автоматично вимикається.

## Backup-и

Перед записом у GPKG створюється backup у:

```text
C:\tmp
```

Типові імена:

```text
C:\tmp\oldmaps_before_auto_update_YYYYMMDD_HHMMSS.gpkg
C:\tmp\oldmaps_before_missing_overviews_YYYYMMDD_HHMMSS.gpkg
```

## Логи для довгого запуску

Для ручного запуску з логом:

```powershell
$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
python update\auto_update_oldmaps.py --overview-existing-missing --upload-overview --upload-gpkg *> "C:\tmp\oldmaps_auto_$stamp.log"
```

Для background-запуску:

```powershell
$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$out = "C:\tmp\oldmaps_auto_$stamp.out.log"
$err = "C:\tmp\oldmaps_auto_$stamp.err.log"
$report = "C:\tmp\oldmaps_auto_$stamp.json"
Start-Process -WindowStyle Hidden -PassThru python -ArgumentList @(
    "-u",
    "update\auto_update_oldmaps.py",
    "--overview-existing-missing",
    "--upload-overview",
    "--upload-gpkg",
    "--report-json",
    $report
) -WorkingDirectory (Get-Location).Path -RedirectStandardOutput $out -RedirectStandardError $err
```

Перевірити останній лог:

```powershell
Get-Content C:\tmp\oldmaps_auto_*.out.log -Tail 80
Get-Content C:\tmp\oldmaps_auto_*.err.log -Tail 80
```

## Windows Task Scheduler

Приклад створення щоденного запуску о 03:30:

```powershell
$action = New-ScheduledTaskAction `
    -Execute "python" `
    -Argument "update\auto_update_oldmaps.py --overview-existing-missing --upload-overview --upload-gpkg --report-json C:\tmp\oldmaps_auto_latest.json" `
    -WorkingDirectory "E:\onedrive\pyqgis\oldmaps"

$trigger = New-ScheduledTaskTrigger -Daily -At 03:30

Register-ScheduledTask `
    -TaskName "OldMaps Auto Update" `
    -Action $action `
    -Trigger $trigger `
    -Description "Update OldMaps GPKG, overview tiles, and Supabase manifest"
```

Ручний запуск task:

```powershell
Start-ScheduledTask -TaskName "OldMaps Auto Update"
```

Перевірити статус:

```powershell
Get-ScheduledTask -TaskName "OldMaps Auto Update"
Get-ScheduledTaskInfo -TaskName "OldMaps Auto Update"
```

## Перевірки після запуску

Перевірити metadata GPKG:

```powershell
python -c "import sqlite3; c=sqlite3.connect('data/oldmaps.gpkg'); print(dict(c.execute('select key,value from metadata').fetchall())); c.close()"
```

Перевірити кількість шарів без bounds:

```powershell
python -c "import sqlite3; c=sqlite3.connect('data/oldmaps.gpkg'); print(c.execute(\"select count(*) from layers where bounds_json is null or bounds_json='' \").fetchone()[0]); c.close()"
```

Перевірити manifest на Supabase:

```powershell
Invoke-WebRequest -UseBasicParsing "https://aksdhgaczyemtajagiwb.supabase.co/storage/v1/object/public/oldmaps/versions/oldmaps.json"
```

Перевірити GPKG release:

```powershell
Invoke-WebRequest -UseBasicParsing -Method Head "https://aksdhgaczyemtajagiwb.supabase.co/storage/v1/object/public/oldmaps/versions/oldmaps_202608030.gpkg"
```

## Типові проблеми

### `extract_errors` не порожній

Причина: сайт тимчасово не відповів або сторінка змінила структуру.

Дії:

```powershell
python update\auto_update_oldmaps.py --dry-run --skip-bounds --skip-overview --page-retries 4 --page-retry-delay 5
```

Не запускати `--prune-missing`, поки extraction має помилки.

### Є `failed_bounds`

Причина: scanner не знайшов існуючі tile-и в межах бюджету.

Дії:

```powershell
python update\auto_update_oldmaps.py --scan-existing-missing-bounds --skip-overview --max-requests 50000 --seed-radius 25
```

Якщо шар починається з іншого zoom:

```powershell
python update\auto_update_oldmaps.py --scan-zooms 14,13 --scan-existing-missing-bounds --skip-overview
```

### Supabase upload failed

Перевірити:

- чи існує `SUPABASE.ENV`;
- чи коректні ключі;
- чи bucket доступний;
- чи немає некоректної вкладеності в `generated_server_tiles`.

Повторити тільки GPKG release:

```powershell
python update\publish_gpkg_release.py --upload
```

Повторити тільки missing overview tiles:

```powershell
python update\generate_missing_overview_tiles.py --upload
```

## Команди, які найчастіше потрібні

Dry-run:

```powershell
python update\auto_update_oldmaps.py --dry-run --skip-bounds --skip-overview
```

Повний регулярний запуск:

```powershell
python update\auto_update_oldmaps.py --overview-existing-missing --upload-overview --upload-gpkg
```

Повний запуск із pruning:

```powershell
python update\auto_update_oldmaps.py --prune-missing --overview-existing-missing --upload-overview --upload-gpkg
```

Тільки publish поточного GPKG:

```powershell
python update\publish_gpkg_release.py --upload
```

Тільки missing overview tiles:

```powershell
python update\generate_missing_overview_tiles.py --upload
```
