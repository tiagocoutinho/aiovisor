main = {
    "name": "BL00",
}

web = {"port": 8091, "host": "127.0.0.1"}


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
    ("mariadb", 1),
    ("redis", 1),
    ("postgres", 1),
    ("TangoDB", 1),
]

programs = {
    name: prog for type, n in prog_count for name, prog in progs(type, n).items()
}

programs["exits ok"] = {
    "command": ["python", "main.py", "BadDog", "A", "1", "0", "0.5"],
    "startsecs": 0.1,
    "group": "error",
}

programs["exits bad"] = {
    "command": ["python", "main.py", "BadDog", "B", "1", "69", "0.5"],
    "startsecs": 0.1,
    "group": "error",
}

programs["stops bad"] = {
    "command": ["python", "main.py", "BadDog", "D", "-1", "0", "3"],
    "startsecs": 0.1,
    "stopwaitsecs": 1,
    "group": "error",
}

programs["fails"] = {
    "command": ["python", "main.py", "BadDog", "C", ".5", "0", "0.5"],
    "startsecs": 2,
    "group": "error",
}


aiovisor = {
    "BL00-OH": {"url": "http://localhost:8092"},
    "BL00-EH": {"url": "http://localhost:8093"},
}
