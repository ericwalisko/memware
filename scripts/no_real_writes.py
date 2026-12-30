#!/usr/bin/env python3
"""No test may write to a real folder. Import this first, before any module that a test is about.

    import no_real_writes                  every write in the real home, /Library or /Volumes is refused from here on
    no_real_writes.own_home()              and HOME is an empty folder of this run's own, removed when it ends

A test is written against the code of today and is also run against the code of yesterday (that is what a red-first
proof is), so the code under test is not trusted to stop where the test expects it to. Python itself reports every file
it is about to open or change (sys.addaudithook), and one in a real folder is refused before it is touched. Reading stays
allowed. The hook cannot be taken out again.

Real is the whole home folder, not a list of folders in it: the account's own home, whatever HOME says, and the folder
HOME names when this module is imported, so a test of the guard gives a child process an invented home and nothing real
is within reach. Inside a real home three places are allowed, because a build machine keeps them there: the checkout this
file is in, the temp folder and a CI runner's temp folder. Of two folders that both hold a path the inner one counts.

The hook does not follow a program that a test starts, so what the program is given is judged instead. It is refused with
no HOME or a real one, with a working folder in a real home, its own or the one it would inherit, and with an argument that
is a path in one (git -C <checkout>, dd of=<file>). So a run that is started from the home itself can start no program.
Whatever swallows a refusal, the run ends with exit code 1 and says where it was.

It cannot see, because Python does not report them, or not with what is needed to judge them:
  - what a started program does with a real path that is written in its own code, in a shell command line, in a file or in
    a variable other than HOME, or through a system service that ignores HOME (launchctl, defaults, osascript);
  - what a live service on this machine does in the home when a test asks it to, over HTTP or a socket;
  - a file opened for writing by a bare name inside a folder held open (os.open with dir_fd), os.mkfifo and os.mknod;
  - a process that multiprocessing starts, and one that fork leaves is guarded but does not turn the run red;
  - a database file named in SQL (ATTACH, VACUUM INTO), and anything a C library opens by itself;
  - the program itself, when it is a script in a real home, because tools are installed there, and a real path further inside
    an argument (--env=HOME=/x, src:/x, file:///x);
  - a relative path given to a program (git -C ../other): it cannot be told from a bad name that a test tries on purpose;
  - on Windows any argument of a program (Python reports one line of text there), and one started by os.startfile or
    os.spawn*; elsewhere a file that os.posix_spawn is told to open for the program (file_actions);
  - a swallowed refusal in a pytest-xdist worker: the write is refused, but the run does not end with exit code 1.
It refuses one thing that is harmless: setting the times or the mode of a link, not of what it leads to, when that is in a
real home (shutil.copytree with symlinks=True over such a link). Python does not say which of the two is meant.

The home of this file is personal-os, orchestration/no_real_writes.py. Every other repo holds a copy, unedited, and the
weekly removal_check.py there says when a copy is behind. Python 3.9 and later, standard library only.
"""
import atexit
import os
import re
import shutil
import sys
import tempfile
import traceback
import urllib.parse

WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
# The audit events that change what they name -> where in their arguments each path is, and the open folder it is relative
# to (shutil.rmtree removes by name inside a folder it holds open). ENTRIES change the name itself, so a link in the last
# place is not followed; FILES change what it leads to.
ENTRIES = {"os.rename": ((0, 2), (1, 3)), "os.link": ((0, 2), (1, 3)), "os.symlink": ((1, 2),), "os.remove": ((0, 1),),
           "os.mkdir": ((0, 2),), "os.rmdir": ((0, 1),), "shutil.rmtree": ((0, 1),), "_winapi.CreateJunction": ((1, None),)}
FILES = {"os.chmod": ((0, 2),), "os.chown": ((0, 3),), "os.utime": ((0, 3),), "os.chflags": ((0, None),),
         "os.truncate": ((0, None),), "os.setxattr": ((0, None),), "os.removexattr": ((0, None),), "socket.bind": ((1, None),),
         "_winapi.CopyFile2": ((1, None),)}        # Windows, Python 3.12 and later: all that shutil.copy2 reports there
# The audit events that start another program -> where its arguments, its working folder and its environment are.
CHILDREN = {"subprocess.Popen": (1, 2, 3), "os.exec": (1, None, 2), "os.posix_spawn": (1, None, 2), "os.system": (None, None, None)}
HOME_VARIABLE = "USERPROFILE" if os.name == "nt" else "HOME"
# Python's own ctypes.util.find_library starts this on Linux, with no HOME. It prints the system's list of libraries. From
# Python 3.13 subprocess reports one start twice: as its own and as the os.posix_spawn it makes of it.
LIBRARY_LIST = ("/sbin/ldconfig", ["/sbin/ldconfig", "-p"])


class RealFolderWrite(BaseException):
    """Not an Exception: code under test that catches those must not turn a refusal into a passing test."""


def _spellings(path, entry=False):
    """The path as written and with its links followed: a folder in the home may be a link to another one."""
    path = os.path.abspath(path)
    if path.startswith("/Volumes/"):               # judged by its name alone: not even a look at another disk
        return {path.casefold()}
    real = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path)) if entry else os.path.realpath(path)
    both = {path.casefold(), real.casefold()}
    data = "/system/volumes/data"                  # macOS: the same folders under a second name that no link shows
    return both | {s[len(data):] for s in both if s.startswith(data + "/")}


def _account_home():
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):                # Windows, or a container's user with no entry
        return os.path.expanduser("~")


def _checkout():
    """The checkout this file is in. A build machine gets the files without .git, so .github counts too."""
    here = folder = os.path.dirname(os.path.abspath(__file__))
    while True:
        if any(os.path.exists(os.path.join(folder, mark)) for mark in (".git", ".github")):
            return folder
        if folder == os.path.dirname(folder):
            return here
        folder = os.path.dirname(folder)


HOMES = tuple(sorted({_account_home(), os.path.expanduser("~")}))
REAL = {s for folder in HOMES + ("/Library", "/Volumes") for s in _spellings(folder)}
# A place that is itself a real home, or holds one, allows nothing: HOME=/ or a temp folder that is the home.
ALLOWED = {s for folder in (_checkout(), tempfile.gettempdir(), os.environ.get("RUNNER_TEMP")) if folder
           for s in _spellings(folder)} - REAL
# What a program may be pointed at though it is in a home: the Python that runs the test, which may be installed there.
PYTHON = {s for folder in (sys.prefix, sys.base_prefix) for s in _spellings(folder)} - REAL
SYSTEM = {s for s in _spellings("/Library")}       # full of tools and fonts that a program is rightly pointed at
_own = []                                          # own_home()'s folder
refusals = []


def _inside(path, folder):
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _judge(spelling, real=REAL, allowed=ALLOWED):
    """Is the innermost folder that holds it a real one?"""
    return (max((len(f) for f in real if _inside(spelling, f)), default=0)
            > max((len(f) for f in allowed if _inside(spelling, f)), default=0))


def is_real(path, entry=False):
    """Would a write to `path` land in a real folder? `entry`: the name itself is changed, not what it leads to."""
    if not isinstance(path, (str, bytes, os.PathLike)):
        return False
    path = os.fsdecode(path)
    return bool(path) and not path.startswith("\0") and any(_judge(s) for s in _spellings(path, entry))


def _opened(number):
    """The path of an open file or folder, or None: a pipe or a socket has none."""
    try:
        if sys.platform == "darwin":
            import fcntl
            path = os.fsdecode(fcntl.fcntl(number, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0"))
        else:
            path = os.readlink("/proc/self/fd/%d" % number)
    except OSError:
        return None
    return path if os.path.isabs(path) else None


def _within(path, folder):
    """`path` in full, when it is a name inside an open folder, or the number of an open file."""
    if isinstance(path, int):
        return _opened(path)                       # opened for reading it was allowed, and its mode can still be changed
    if not isinstance(folder, int) or folder < 0 or not isinstance(path, (str, bytes, os.PathLike)) or os.path.isabs(path):
        return path
    return os.path.join(_opened(folder) or "", os.fsdecode(path))


def _database(name):
    """The file a sqlite3.connect may write, or None. An address (file:...?mode=ro) says itself that it only reads."""
    if not isinstance(name, (str, bytes, os.PathLike)):
        return None
    name = os.fsdecode(name)
    if name in ("", ":memory:"):
        return None
    if not name.startswith("file:"):
        return name
    address = urllib.parse.urlsplit(name)
    asked = urllib.parse.parse_qs(address.query)
    if asked.get("mode", [""])[-1] in ("ro", "memory") or asked.get("immutable", ["0"])[-1] not in ("0", "no", "off", "false"):
        return None
    path = urllib.parse.unquote(address.path)
    if os.name == "nt":
        path = re.sub(r"^/(?=[A-Za-z]:)", "", path)  # file:///C:/x
    return None if path in ("", ":memory:") else path


def _refuse(what):
    where = [f for f in traceback.extract_stack() if f.filename != __file__]
    refusals.append("%s\n%s" % (what, "".join(traceback.format_list(where[-6:]))))
    raise RealFolderWrite(what)


def _child(arguments, folder, environment):
    """Why this program may not be started, or None."""
    home = [os.fsdecode(v) for k, v in (os.environ if environment is None else environment).items() if os.fsdecode(k) == HOME_VARIABLE]
    if not home or not home[-1] or is_real(home[-1]):
        return "with the real HOME, or with none: give it one of its own"
    try:
        here = os.getcwd()
    except OSError:                                # it was removed: nothing can be written in it
        here = "/"
    folder = here if folder is None else os.path.join(here, os.fsdecode(folder))
    if is_real(folder):
        return "in a real folder: %s" % folder
    for argument in [] if arguments is None or isinstance(arguments, (str, bytes)) else list(arguments)[1:]:
        text = os.fsdecode(argument)
        # as it stands, after a "=" (--root=/x, of=/x, HOME=/x), and glued to an option's letter (-C/x)
        for path in {text, text.partition("=")[2], re.sub(r"^-\w", "", text)}:
            if os.path.isabs(path) and "\0" not in path and any(_judge(s, REAL - SYSTEM, ALLOWED | PYTHON) for s in _spellings(path)):
                return "on a real folder: %s" % text
    return None


def _guard(event, args):
    entry = event in ENTRIES
    if event == "open":
        path, mode, flags = args
        paths = [path] if (flags or 0) & WRITES or set(mode or "") & set("wax+") else []
    elif entry or event in FILES:
        paths = [_within(args[p], args[d] if d is not None and d < len(args) else None) for p, d in (ENTRIES if entry else FILES)[event]]
    elif event == "sqlite3.connect":
        paths = [_database(args[0])]
    elif event in CHILDREN:
        if event in ("subprocess.Popen", "os.posix_spawn") and tuple(args[:2]) == LIBRARY_LIST:
            return
        why = _child(*(None if at is None else args[at] for at in CHILDREN[event]))
        if why:
            _refuse("a test may not start a program " + why)
        return
    else:
        return
    for path in paths:
        if is_real(path, entry):
            _refuse("a test may not write to a real folder: %s %s" % (event, os.fsdecode(path)))


def own_home():
    """HOME is an empty folder of this run's own from here on, and so is that of every program it starts. Every test file may
    say it: the first makes the folder, and the others leave HOME as it is."""
    if not _own:
        folder = tempfile.mkdtemp(prefix="test-home-")
        owner = os.getpid()
        atexit.register(lambda: os.getpid() == owner and shutil.rmtree(folder, ignore_errors=True))
        os.environ[HOME_VARIABLE] = folder
        _own.append(folder)
    return _own[0]


def _end(owner=os.getpid()):
    """The last thing the run does: a refusal that something swallowed still ends it red."""
    if refusals and os.getpid() == owner:
        try:
            sys.stdout.flush()
            sys.stderr.write("\nno_real_writes: %d refused, so this run fails. The first:\n%s" % (len(refusals), refusals[0]))
            sys.stderr.flush()
        finally:                                   # also when one of the two is closed
            os._exit(1)


sys.dont_write_bytecode = True                     # Python's own .pyc files may go to the home folder
atexit.register(_end)
sys.addaudithook(_guard)
