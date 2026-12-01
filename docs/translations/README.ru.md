Оригинал — английский README (источник истины): https://github.com/laaielichter/Gulliver/blob/main/README.md

## Быстрый старт (2 минуты, без хранилища данных)

Впервые используете Gulliver? Начните с [пошагового руководства](../../docs/tutorial.md) на демо-базе (inspect → preflight → lint → fix → rehearse → run → receipt).

```bash
pip install gulliver-mcp
gulliver demo                       # создаёт gulliver_demo.duckdb с 5 млн событий
export GULLIVER_DSN=gulliver_demo.duckdb

gulliver inspect
gulliver preflight "select country, count(*) from events e join users u on e.user_id = u.user_id group by 1"
gulliver lint "select * from events e, users u"           # GV003: join без условия -> заблокировано
gulliver preflight "select * from read_csv('/etc/passwd')" # GS004: файл вне разрешённых папок -> заблокировано
gulliver rehearse "select a.event_id, b.event_id from events a join events b on a.user_id = b.user_id"
```

Последний пример — классическая ошибка агента: self-join по неуникальному ключу. Репетиция предсказывает полный
результат (около 255 млн строк из таблицы в 5 млн) и предупреждает, что запрос умножает строки, ещё до запуска.

```
| Sample | Runtime  | Output rows |
|--------|----------|-------------|
| 1%     | 0.4955s  | 2,538,840   |
| 3%     | 1.2153s  | 7,625,948   |
| 10%    | 4.0825s  | 25,531,916  |

Prediction for 100%: output rows 256,655,285 (range 179,658,700 - 384,982,928), confidence high
Warning: the query multiplies rows: about 256,655,285 output rows from at most 5,000,000 input rows per table (51x)
```

Реальный полный запуск возвращает 254,966,150 строк.

Добавьте `--json` к любой команде, чтобы получить вывод в формате, пригодном для машинной обработки. Коды возврата: `0` — успех, `1` — ошибка, `2` — заблокировано,
`3` — нужна репетиция или подтверждение, `4` — проверка данных не прошла. Поэтому Gulliver можно использовать и как проверку в CI.

## Установка MCP-сервера

Gulliver — MCP-сервер (stdio или Streamable HTTP), опубликованный на [PyPI](https://pypi.org/project/gulliver-mcp/)
и [npm](https://www.npmjs.com/package/gulliver-mcp). Запускайте его через [uv](https://docs.astral.sh/uv/) или через npx
(который внутри использует uv):

```bash
uvx gulliver-mcp --dsn path/to/warehouse.duckdb
npx -y gulliver-mcp --dsn path/to/warehouse.duckdb
```

Укажите базу через `--dsn` или [`gulliver.toml`](../../README.md#configuration) с подключениями и лимитами (`--config`).
Нет хранилища? Выполните `gulliver demo` и используйте `gulliver_demo.duckdb`.

### Claude Code

```bash
claude mcp add gulliver -- uvx gulliver-mcp --dsn /abs/path/data.duckdb
```

Или установите плагин: он добавляет MCP-сервер и skill с рабочим процессом репетиции:

```
/plugin marketplace add laaielichter/gulliver
/plugin install gulliver@gulliver
```
