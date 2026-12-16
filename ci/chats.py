# Print the chats and the marker chat found in the local Neutral databases, read-only.
import pathlib, sqlite3, sys
home = pathlib.Path(sys.argv[1]); total = marker = 0
for db in sorted(home.rglob("*.db")):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    for (t,) in con.execute("select name from sqlite_master where type='table'"):
        cols = [r[1] for r in con.execute(f'pragma table_info("{t}")')]
        if "title" in cols and "conversation" in t:
            total += con.execute(f'select count(*) from "{t}"').fetchone()[0]
            marker += con.execute(f'select count(*) from "{t}" where title=?', ("upgrade-check-chat",)).fetchone()[0]
print(f"chats={total} marker={marker}")
