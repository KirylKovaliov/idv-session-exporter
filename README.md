# idv-session-exporter

`export_not_completed.py` finds sessions in the `NOT_COMPLETED` status, prints statistics and exports the sessions
that hold a document into `.idv` packages.

## Requirements

- IDV **3.10**. It exports packages without a password. Newer builds always encrypt them, and the script stops with
  an error there.
- Python 3.10 or newer, standard library only.
- A user or an API key that may list and read sessions and read transfer resources.

## Usage

Look at the statistics first, nothing is written:

```bash
python3 export_not_completed.py --url https://idv.example.com --username admin --dry-run
```

Export:

```bash
python3 export_not_completed.py --url https://idv.example.com --username admin -o ./output
```

With an API key:

```bash
IDV_API_KEY=... python3 export_not_completed.py --url https://idv.example.com -o ./output
```

## Options

| Option               | Default    | Description                                                        |
|----------------------|------------|--------------------------------------------------------------------|
| `--url`              | required   | Backoffice URL                                                     |
| `--apikey`           |            | API key, or env `IDV_API_KEY`                                      |
| `--username`         |            | User name, or env `IDV_USERNAME`                                   |
| `--password`         | prompt     | Password, or env `IDV_PASSWORD`                                    |
| `-o`, `--output`     | `output`   | Output directory                                                   |
| `--workflow-id`      | all        | Only this workflow, can be repeated                                |
| `--older-than-hours` | `24`       | Skip sessions active more recently, `0` counts all of them         |
| `--include-junk`     | off        | Export sessions without a document too                             |
| `--batch-size`       | `20`       | Sessions per package, 1 to 100                                     |
| `--dry-run`          | off        | Statistics only                                                    |
| `--insecure`         | off        | Do not verify the TLS certificate                                  |

An API key takes precedence over a user name and password.

## Categories

| Category           | Meaning                                                              |
|--------------------|----------------------------------------------------------------------|
| `with_document`    | Has a `REGULA_DOC_READER` file or a `DOCUMENT` card                  |
| `junk_empty`       | No files and no cards                                                |
| `junk_no_document` | Has some data (a selfie, an attachment, ...), but no document        |

A session updated within the last `--older-than-hours` hours may still be in progress: it is not counted in any
category and is not exported.

## Output

```
output/
└── 20261224-164000/
    ├── sessions-0001.idv   # packages of exported sessions
    ├── sessions-0002.idv
    ├── sessions.csv        # every session found, with its category and package name
    └── report.json         # totals and problems
```

`report.json` lists two kinds of problems:

- `notExported`: sessions that did not get into any package.
- `exportedWithMissingFiles`: sessions whose package lacks some of their files, usually because the storage could not
  return them.

Exit code: `0` success, `1` cannot log in or read sessions, `2` some sessions are in one of the two lists above.

## Personal data

The packages are **not encrypted** and hold documents and other personal data. The script makes the output readable
by the current user only and keeps it out of git. Move it over secure channels and delete it when it is no longer
needed.
