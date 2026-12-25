# KaggleGDrive

[![CI](https://github.com/MostafaKd/KaggleGDrive/actions/workflows/ci.yml/badge.svg)](https://github.com/MostafaKd/KaggleGDrive/actions/workflows/ci.yml)

Google Drive for Kaggle Notebooks in one line, with the same syntax and paths as Colab.

```python
!pip install -q kagglegdrive

from kagglegdrive import drive
drive.mount('/content/drive')
```

Open the link, approve and paste the code back. No API keys, secrets or Google Cloud setup. (You can also use [your own login](#two-ways-to-sign-in).) Internet must be on in the notebook's settings panel.

Then use your files as in Colab:

```python
df = pd.read_csv('/content/drive/MyDrive/data/train.csv')
df.to_csv('/content/drive/MyDrive/results.csv')   # uploaded automatically

drive.flush_and_unmount()                         # finish all uploads before you leave
```

## Mount one folder

Kaggle does not allow real mounts, so your files are copied to the notebook when you mount. If your Drive is large, mount only the folder you need. Its path stays the same as in Colab:

```python
drive.mount('/content/drive', folder='projects/cats')
# files are in /content/drive/MyDrive/projects/cats
```

Without `folder`, Drives with more than 2,000 files or 5 GB are refused. Use `folder='/'` to download everything anyway.

## Two ways to sign in

| | 1. Google sign-in (default) | 2. Your own login |
|---|---|---|
| Setup | None | Once, in Google Cloud |
| In each session | Open a link, approve and paste a code | Nothing |
| Works with "Save & Run All" | No | Yes |
| Google request limit | Shared with all `gcloud` users | Your own |

### 1. Google sign-in

This is what most people need. It uses Google's own `gcloud` tool, as Colab does:

```python
drive.mount('/content/drive')
```

### 2. Your own login

Do this setup once:

1. In the [Google Cloud console](https://console.cloud.google.com/), create a project, enable the Google Drive API, and create an OAuth client of type "Desktop app". Set the app's publishing status to "In production", because in "Testing" the login expires after 7 days.
2. On your own computer, run `pip install google-auth-oauthlib`, then:

   ```python
   from google_auth_oauthlib.flow import InstalledAppFlow

   scopes = ['https://www.googleapis.com/auth/drive']
   flow = InstalledAppFlow.from_client_secrets_file('client_secret.json', scopes)
   print(flow.run_local_server(port=0).to_json())
   ```

3. Save the printed text as a Kaggle secret named `GOOGLE_DRIVE` (**Add-ons > Secrets**). It gives access to your whole Drive, so never paste it into a notebook.

In the notebook:

```python
import json
from google.oauth2.credentials import Credentials
from kaggle_secrets import UserSecretsClient
from kagglegdrive import drive

login = json.loads(UserSecretsClient().get_secret('GOOGLE_DRIVE'))
drive.mount('/content/drive', credentials=Credentials.from_authorized_user_info(login))
```

## What happens to my files?

| You do this in the notebook | On Drive |
|---|---|
| Create or overwrite a file | Uploaded about 5 to 10 seconds after you finish writing |
| Rename or move a file | Renamed or moved; its link and sharing stay |
| Delete a file or folder | Moved to the Drive trash, where you can restore it |

Changes made on Drive, including deletions, reach the notebook within about a minute. If a file changes on both sides, the newer version wins and the other is kept beside it as `name.conflict-…`.

> **Deleting files to free disk space also deletes them from Drive.** Call `drive.flush_and_unmount()` instead. It removes the local copies and leaves Drive as it is.

If Kaggle stops the session, files that were still uploading are lost. Call `drive.sync()` after saving something important: it returns when everything is on Drive, and raises an error if a file could not be synced.

## Functions

| Function | |
|---|---|
| `drive.mount(mountpoint, force_remount=False, timeout_ms=120000, readonly=False)` | As in Colab. `readonly=True` never changes your Drive |
| `drive.flush_and_unmount()` | As in Colab. Also deletes the local copies and the sign-in |
| `drive.sync()` | Extra: sync now and wait |

`mount()` has two extra options: [`folder`](#mount-one-folder) and [`credentials`](#2-your-own-login). `timeout_ms` is accepted but not used.

## Differences from Colab

- Files are downloaded when you mount, not when you open them. They need disk space, but reading them is as fast as reading any local file, so there is no need to copy them into the session first.
- For a dataset of many small files, keep one zip file in Drive, which downloads faster. Extract it outside the mounted folder, for example to `/kaggle/temp`, or every extracted file is uploaded to Drive.
- With `readonly=True`, you can still write local files, but they are not uploaded.
- Google Docs, Sheets and other files without regular content are not shown. Shared drives and "Shared with me" are not available. Symbolic links are not uploaded.
- The default sign-in does not work with "Save & Run All", because nobody is there to approve it. Use [your own login](#2-your-own-login) for that.

## Before you sign in

- **The default sign-in is broad.** It uses Google's own `gcloud` tool, so Google shows the name "Google Cloud SDK" and asks for your whole Drive and any Google Cloud resources you have. Other code in the same notebook could use it too, so only run code you trust.
- **The default sign-in is temporary.** It is kept in a private temporary folder, never in the notebook output, and deleted by `drive.flush_and_unmount()` or when the session ends. To withdraw access completely, remove "Google Cloud SDK" at <https://myaccount.google.com/permissions>.
- **Do not mount inside `/kaggle/working`** if your files are private. That folder becomes the notebook's output, which is public if the notebook is.

## Problems

| Message | What to do |
|---|---|
| `NetworkError` | Turn on Internet in the notebook settings |
| `AuthError` | Run `drive.mount()` again and allow every permission Google lists. Work or school accounts may block this |
| `RateLimitError` | Wait a few minutes, or use [your own login](#2-your-own-login). All `gcloud` users share one request limit |
| `StorageFullError` | Free some Google Drive space |

## Contributing

Bug reports and pull requests are welcome. The tests need no Google account:

```bash
pip install -e ".[dev]"
pytest && ruff check . && ruff format --check . && mypy
```

MIT licensed. Not affiliated with Google or Kaggle.
