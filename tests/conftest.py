import os

# app.main baut beim Import eine App und braucht dafür ROLE.
os.environ.setdefault("ROLE", "host")
