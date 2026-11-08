main = {
    "name": "BL00-EH",
}

web = {"port": 8093, "host": "127.0.0.1"}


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
    ("PLC", 1),
    ("Vacuum", 2),
    ("redis", 1),
    ("Lima-basler", 1),
    ("Lima-marccd", 1),
    ("Lima-mythen", 1),
    ("Lima-pilatus", 1),
    ("Xia-PFCU", 1),
    ("Sardana", 1),
    ("NI6602", 3),
    ("gepace", 1),
    ("cryocon", 2),

]

programs = {
    name: prog
    for type, n in prog_count
    for name, prog in progs(type, n).items()
}
