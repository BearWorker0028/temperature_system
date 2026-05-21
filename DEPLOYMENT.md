# Temperature System Deployment

## Target Architecture

```text
Temperature sensor / Modbus reader
        |
        | HTTP POST /api/temperatures
        v
Dynamic backend server (Flask on Render / Fly.io / AWS)
        |
        | Server-Sent Events /api/temperature_stream
        v
Frontend monitor page (Flask template or static HTML hosting)
```

The current implementation keeps the local workflow working. The reader still writes SQLite locally, and it can also publish each batch to a remote backend when enabled.

## Backend

Deploy this repository as a Python web service.

Required environment variables:

```text
CORS_ORIGIN=*
DATA_ROOT=/var/data
```

For stricter production use, replace `*` with the frontend origin, for example:

```text
CORS_ORIGIN=https://your-name.github.io
```

The included `Procfile` starts the backend with:

```text
gunicorn app:app
```

## Supabase PostgreSQL MVP

For a free MVP, use Supabase PostgreSQL as the cloud database and Render as the web/API host.

1. In Supabase, open SQL Editor and run `supabase_schema.sql`.
2. Click `Connect` in the Supabase dashboard.
3. Copy the pooled PostgreSQL connection string.
4. In Render, set:

```text
DATABASE_URL=<your Supabase pooled connection string>
CORS_ORIGIN=*
```

The app uses Supabase when `DATABASE_URL` is set. If `DATABASE_URL` is not set, it falls back to local SQLite.

## Render SQLite With Persistent Disk

SQLite on Render is a file on the web service filesystem. Render's default filesystem is ephemeral, so SQLite persistence needs a persistent disk. Use this only if you choose the paid Render disk route instead of Supabase.

```text
DATA_ROOT=/var/data
```

Without a persistent disk, these files can disappear after redeploys or restarts.

## Sensor / Data Source

On the computer connected to the Modbus device, set:

```text
API_BASE=https://your-backend.example.com
PUBLISH_TO_API=1
```

Then run:

```text
python modbus_reader.py
```

The reader posts data to:

```text
POST /api/temperatures
```

Accepted payload shape:

```json
{
  "timestamp": "2026-05-20 14:30:00",
  "readings": {
    "ch01": {"name": "Channel 1", "value": 25.4, "status": "NORMAL"},
    "ch02": {"name": "Channel 2", "value": 27.1, "status": "TRIGGERED"}
  }
}
```

## Static Frontend

If the HTML is hosted separately from Flask, set the backend base URL before the main script runs:

```html
<script>
  window.TEMP_API_BASE = "https://your-backend.example.com";
</script>
```

When served by Flask directly, no extra frontend setting is needed.
