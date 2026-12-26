"""Read one fixed retained review from a read-only operator snapshot."""
from hashlib import sha256
import json
from pathlib import Path
import sys



def render_selected(archive):
    """Stage only the fixed, independently reviewed practice renderer and workers."""
    import io
    import subprocess
    import tarfile
    import tempfile
    pins = {
        "cards.py": "6ddd37e1135092e6a2011e516a68d690d257cf174aaab9b83dd1ce8e6a48b64b",
        "marks.py": "42a0dbe504cd8da8045c260f26b5758cc491fafbb40852620b1e32acdc1a1b5e",
        "missed.py": "85277b880765af0942cb730348c4a1fe3ac33d1a5ca98dc04e77172188ab184f",
        "progress.py": "cd53aa370388705526864bdc506a09307fc881dad5b5bac1bd02fbf9739637e9",
        "remaining.py": "9fab2eddaf98566c1b5710eff53cec6411f350512671a91c558c1050284d1822",
        "render.py": "15767e1a5558ccce45286f7fc180cbf7ef202219d78b82c1f21fb170963fdb3f",
        "score.py": "80c3f06853d98f75deaa7cb2b08a6247e3ef8edee87df7663194c26a8c82a691",
    }
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, tarfile.open(
        fileobj=io.BytesIO(archive), mode="r:"
    ) as selected:
        for name, digest in pins.items():
            if name in ("marks.py", "remaining.py"):
                member = selected.getmember(name)
                if not member.isfile():
                    raise ValueError("unexpected worker artifact")
                raw = selected.extractfile(member).read()
            else:
                raw = (Path("/renderer") / name).read_bytes()
            if sha256(raw).hexdigest() != digest:
                raise ValueError("renderer input changed")
            (Path(tmp) / name).write_bytes(raw)
        return subprocess.run(
            [sys.executable, "-BS", "render.py"], cwd=tmp, env={},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True, timeout=2,
        ).stdout



def check_staged_page():
    """Require the fixed isolated browser exercise before acknowledging a preview."""
    import subprocess

    pins = {
        "check.cjs": "e51ed442e522e1c89f3b68a66136381abc579bb013c333decb6367a6d4f37cc3",
        "keys.py": "2a54e7d9221fcb30702aada9d72601806ed70f0fbfeb31910cbb2593b6660ab1",
        "owner.py": "674e513553395bf33e37b504f54b9c4ccc311b001b634ac17ada7d4928a2f28f",
        "server.py": "73dab91cfbf922f7d64ce3e4dc6960a8a04a49b7babd4dd3d29d7167192d573c",
    }
    for name, digest in pins.items():
        if sha256((Path("/work") / name).read_bytes()).hexdigest() != digest:
            raise ValueError("browser dependency changed")
    run = subprocess.run(
        ["/usr/bin/node", "/work/check.cjs"], cwd="/work",
        env={"HOME": "/tmp", "PATH": "/usr/bin:/bin", "NODE_PATH": "/modules"},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=8,
    )
    evidence = sha256(run.stdout).hexdigest()
    if evidence != "8928e61fe0287d5dc030f929bbead2d3bcefb0a5da41d24fe3075ba5574aba07":
        raise ValueError("incomplete browser evidence")
    print(run.stdout.decode("ascii"), end="", file=sys.stderr)
    return evidence


def verify(root, brief):
    def checked(name, pin):
        raw = (root / name).read_bytes()
        if sha256(raw).hexdigest() != pin:
            raise ValueError("review evidence mismatch")
        return raw

    acceptance = "3fded5fc5b99e599dd3983b7df648e82fa999480ab16e1f2e74100b10c352f2e"
    record = json.loads(checked("acceptance-result.json", acceptance))
    result = json.loads(checked("result.json", record["result_sha256"]))
    pin = sha256(brief).hexdigest()
    if pin != result["brief_sha256"] or any(
        item["state"] != "review_required" or item["live_dispatch_authorized"] is not False
        for item in (result, record)
    ):
        raise ValueError("unmatched review")
    checked("generation-batch.json", result["generation_batch_sha256"])
    archive = checked("selected.tar", record["archive_sha256"])
    checked("browser.log", record["browser_sha256"])
    tests = json.loads(checked("execution.json", record["execution_sha256"]))
    if [row["path"] for row in tests] != result["review_plan"]["tests"]["selected"] or not tests:
        raise ValueError("incomplete test suite")
    for row in tests:
        if (row["exit"] != 0 or row["result"] != record["result_sha256"]
                or row["archive"] != record["archive_sha256"] or row["state"] != "review_required"):
            raise ValueError("invalid test result")
    preview = "71f8d56204bf0d825a2e2ddd0336b31163760fe357f1f2433cab27bc77c393a5"
    publication = {"marks.html", "url"}.intersection(path.name for path in root.iterdir())
    if len(publication) == 1:
        raise ValueError("incomplete publication evidence")
    if publication:
        installed = checked("marks.html", preview)
        url = checked("url", "ca93ff83bf2598f1beaedf69017b05d956cec8232757fe0653b4b7c8fd590b11").decode("ascii")
    rendered = render_selected(archive)
    if sha256(rendered).hexdigest() != preview:
        raise ValueError("rendered output differs from approved digest")
    print("verified staged render", len(rendered), sha256(rendered).hexdigest(), file=sys.stderr)
    checked("mobile2.log", "07ebd0cfadb689be0f341d199c07f5c1628768698ffc7d924eb83b01753dcb0c")
    from private_preview import publish_marks
    publish_marks(rendered)
    binding = " ".join((pin, record["result_sha256"], acceptance, preview, check_staged_page()))
    receipt = sha256(binding.encode("ascii")).hexdigest()
    if not publication:
        return "staged " + receipt
    if installed != rendered:
        raise ValueError("installed preview mismatch")
    return "review_required " + receipt + " " + url


def assess_points():
    """Read only the exact retained synthetic archives in the isolated reviewer."""
    import os
    import subprocess
    import tarfile
    import tempfile
    import io

    import time
    deadline = time.monotonic() + 7.5

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("assessment deadline")
        return seconds

    if not hasattr(os, "getuid") or os.getuid() != 65534:
        raise ValueError("isolated reviewer required")
    assets = Path(__file__).parent / "assets" / "practice"
    # Only the fixed, reviewed points archive supplies the change set and tests.
    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location("offline_factory_review_plan",
                                   Path(__file__).with_name("offline_factory_review_plan.py"))
    planner = module_from_spec(spec)
    spec.loader.exec_module(planner)
    tests = {}
    sources = {}
    for name, digest, members in [('marks.tar',
  '22c9bbefaa93ede146ee146775a83d98d6f892244d04260f78e9f0b432ab7033',
  ['marks.py', 'remaining.py']),
 ('points.tar',
  '2930661006d11f7725edf50314d7c79d20ea6c4ab9c5e14cb06a9e270eae543e',
  ['awards.py', 'total.py']),
 ('streak.tar',
  'e90b5b19fe57387356cc7b5a724e9c459dbe21b315eeb1cdc1ecf5720a4919b3',
  ['streak.py', 'retry_items.py'])]:
        data = (Path("/handoff") / name).read_bytes()
        if sha256(data).hexdigest() != digest:
            raise ValueError("changed retained archive")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            if name == "points.tar":
                suites = ["test_awards.py", "test_total.py"]
                if sorted(archive.getnames()) != sorted(members + suites):
                    raise ValueError("unexpected points archive layout")
                plan = planner.review_plan(json.dumps({
                    "dependencies": [["total.py", "awards.py"]],
                    "ownership": [["awards.py", "awards-review"], ["total.py", "total-review"]],
                    "coverage": [["awards.py", suites[0]], ["total.py", suites[1]]],
                    "changed": [n for n in archive.getnames() if n in members],
                    "approved": [],
                }).encode())
                if (plan["tests"] != dict(selected=suites, full_suite=False, unmapped=[])
                        or plan["review"] != dict(pending=["awards-review", "total-review"],
                                                  unmapped=[], unassigned=[])):
                    raise ValueError("incomplete review scope")
                for suite in plan["tests"]["selected"]:
                    if not archive.getmember(suite).isfile():
                        raise ValueError("invalid suite")
                    tests[suite] = archive.extractfile(suite).read()
            for module in members:
                item = archive.getmember(module)
                if not item.isfile() or module in sources:
                    raise ValueError("ambiguous module")
                sources[module] = archive.extractfile(item).read()
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        for module, digest in {'awards.py': '9e3e674bb25958ab466ef7bbd07a2e5fcbe03311b6c96288615a625bdd0a67d8',
 'cards.py': '6ddd37e1135092e6a2011e516a68d690d257cf174aaab9b83dd1ce8e6a48b64b',
 'marks.py': '42a0dbe504cd8da8045c260f26b5758cc491fafbb40852620b1e32acdc1a1b5e',
 'missed.py': '85277b880765af0942cb730348c4a1fe3ac33d1a5ca98dc04e77172188ab184f',
 'progress.py': 'cd53aa370388705526864bdc506a09307fc881dad5b5bac1bd02fbf9739637e9',
 'remaining.py': '9fab2eddaf98566c1b5710eff53cec6411f350512671a91c558c1050284d1822',
 'render.py': 'a31fab1b99d395d260f76a03c62a76dce92d8ac0e62eb7e213456754ce3155f2',
 'retry_items.py': '3dec78f54292711cd909dcc3f541b7f0225139a2f3600d98fe274b8da5a180d6',
 'score.py': '80c3f06853d98f75deaa7cb2b08a6247e3ef8edee87df7663194c26a8c82a691',
 'streak.py': '8daef5c19fd1ee59717f27af8c959ca975b1be188b35cbd1385c0c9e8c7c8454',
 'total.py': 'f8beb134b7a72345e9e2dee90d8bb2f11fc8f2f5f1cf20497288130f4f134a75'}.items():
            filename = "points_render.py" if module == "render.py" else module
            raw = sources[module] if module in sources else (assets / filename).read_bytes()
            if sha256(raw).hexdigest() != digest:
                raise ValueError("changed input")
            (Path(tmp) / module).write_bytes(raw)
        if len(tests) != 2:
            raise ValueError("missing review suites")
        for suite, content in tests.items():
            (Path(tmp) / suite).write_bytes(content)
        subprocess.run([sys.executable, "-BS", "-m", "unittest", "-v", *tests],
                       cwd=tmp, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       env={}, check=True, timeout=min(2, remaining()))
        page = subprocess.check_output([sys.executable, "-BS", "render.py"], cwd=tmp,
            stdin=subprocess.DEVNULL, env={}, timeout=min(2, remaining()))
        if sha256(page).hexdigest() != "4a99dddbff7ae1549cf4d8b1bdcb4f9f17105315dfcdcc7eb45c9b32b1846062":
            raise ValueError("changed output")
        (Path(tmp) / "marks.html").write_bytes(page)
        check = (assets / "points_check.cjs").read_bytes()
        if sha256(check).hexdigest() != "3734cfd72eed3ae4a36db7b8ddf4a6bd548cad0ee05a01cbdf9bccf12dc2f41a":
            raise ValueError("changed acceptance")
        (Path(tmp) / "check.cjs").write_bytes(check)
        output = subprocess.check_output(["/usr/bin/node", "check.cjs"], cwd=tmp,
            env={"NODE_PATH":"/modules","HOME":"/tmp","PATH":"/usr/bin:/bin"},
            stdin=subprocess.DEVNULL, timeout=remaining())
        if sha256(output).hexdigest() != "a2d7c77f9b5919a6cd25153aa54ef902f5f159498bfd55af3424751f6bae7d33":
            raise ValueError("incomplete acceptance")
        return page


if __name__ == "__main__":
    if sys.argv[1:] == ["--review-points"]:
        brief = sys.stdin.buffer.read(4097)
        if not brief:
            raise SystemExit(0)
        if sha256(brief).hexdigest() != "bc638de0f1386112e9bc94c0dd41a60e2ac8a3641413e0e98931e288ac86c726":
            raise SystemExit("unexpected review brief")
        print("review accepted pinned brief", file=sys.stderr, flush=True)
        import subprocess
        try:
            page = assess_points()
        except (TimeoutError, subprocess.TimeoutExpired):
            page = b"assessment-timeout\n"
        sys.stdout.buffer.write(page)
        raise SystemExit(0)
    if sys.argv[1:] == ["--assess-points"]:
        sys.stdout.buffer.write(assess_points())
        raise SystemExit(0)
    sys.path.insert(0, "/operator")
    reply = verify(Path("/handoff"), sys.stdin.buffer.read(4097))
    print(reply, flush=True)
    if reply.startswith("staged "):
        sys.stdout.buffer.write(Path("/tmp/preview/marks.html").read_bytes())
