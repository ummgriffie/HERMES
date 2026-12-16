"""One-time paste window: saves the Coinbase key name and private key next to
the bot so every launcher (shortcut, scheduled task, START button) finds them.
Run with pythonw so no console opens. The values go only into
coinbase_keys.json in this folder, readable by your Windows user only."""
import json
import os
import subprocess
import tkinter as tk
from tkinter import messagebox

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "coinbase_keys.json")


def save():
    name = name_box.get().strip()
    pem = key_box.get("1.0", "end").strip()
    if "/apiKeys/" not in name or "PRIVATE KEY" not in pem.upper():
        messagebox.showerror("HERMES", "Need the key name (organizations/.../apiKeys/...) and the full private key block.")
        return
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"key_name": name, "private_key": pem}, f)
    user = os.environ.get("USERNAME", "")
    if user:  # lock the file to this Windows user
        subprocess.run(["icacls", OUT, "/inheritance:r", "/grant:r", f"{user}:F"],
                       capture_output=True, creationflags=0x08000000)
    messagebox.showinfo("HERMES", "Saved. Tell HERMES to test it.")
    root.destroy()


root = tk.Tk()
root.title("HERMES - save Coinbase keys")
tk.Label(root, text="Key name (organizations/.../apiKeys/...)").pack(anchor="w", padx=8, pady=(8, 0))
name_box = tk.Entry(root, width=80)
name_box.pack(padx=8)
tk.Label(root, text="Private key (paste the whole block)").pack(anchor="w", padx=8, pady=(8, 0))
key_box = tk.Text(root, width=80, height=10)
key_box.pack(padx=8)
tk.Button(root, text="SAVE", command=save).pack(pady=8)
root.mainloop()
