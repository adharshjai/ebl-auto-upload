"""Only this helper opens a native picker; it never uploads anything."""
import json
import sys
from PySide6.QtWidgets import QApplication, QFileDialog

if __name__ == "__main__":
    app = QApplication([])
    kind = sys.argv[1]
    if kind == "folder":
        path = QFileDialog.getExistingDirectory(None, "Select completed data folder")
    elif kind == "watch_folder":
        path = QFileDialog.getExistingDirectory(None, "Select the parent folder to watch for new datasets")
    elif kind in ("file", "metadata"):
        path, _ = QFileDialog.getOpenFileName(None, "Select metadata / successful receipt" if kind == "metadata" else "Select completed data file",
            "", "JSON (*.json)" if kind == "metadata" else "All files (*)")
    else:
        raise SystemExit(2)
    print(json.dumps({"path": path}, ensure_ascii=True))
