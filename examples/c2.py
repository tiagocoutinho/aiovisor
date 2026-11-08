main = {
    "name": "BL00-OH",
}

web = {"port": 8092, "host": "127.0.0.1"}


def progs(type, n):
    return {
        f"{type}-{i}": {
            "command": ["python", "main.py", type, f"{i}", "-1", "0", "0.5"],
            "tags": ["demo"],
            "group": "demo",
        }
        for i in range(1, n + 1)
    }


prog_count = [
    ("ser2net", 3),
    ("PLC", 2),
    ("Vacuum", 2),
    ("redis", 1),
    ("fast-shutter", 1),
    ("ID", 1),
    ("Mirror", 1),
    ("Transfocator", 2),
    ("Lima-basler", 2),
]

programs = {
    name: prog
    for type, n in prog_count
    for name, prog in progs(type, n).items()
}
