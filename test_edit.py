#!/usr/bin/env python3
"""edit.py 的回归测试：python3 test_edit.py -v

不碰真实 IDE、不开窗口：
* socket 路径：起一个假窗口（AF_UNIX server），断言 edit 发过去的 JSON 与退出码
* CLI 路径：EDIT_CLI 指到假 CLI，断言 --dry-run 打印的命令行、或它是否真被调用
* 回退：假窗口回 500 / 连上就关，断言 stderr 有提示且假 CLI 真的被执行
* 窗口发现：假 /proc（make_proc）+ 假窗口，测 find_sockets / status 探测 /
  --list / --init；这些在进程内跑，靠 edit.PROC 指到假目录
"""

import atexit
import glob
import importlib.util
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
EDIT = os.path.join(HERE, 'edit.py')
FIXTURES = os.path.join(HERE, 'fixtures', 'protocol.json')
DIR_PLACEHOLDER = '<dir>'        # fixture 里"必须真的是目录"的路径占位（见 load_fixtures）

spec = importlib.util.spec_from_file_location('edit', EDIT)

assert spec is not None and spec.loader is not None      # 本地文件，必然能拿到

edit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(edit)


class FakeWindow:
    """假装是一个 IDE 窗口的 socket：收 POST，按设定回复"""

    def __init__(self, code=200, body='{}', silent=False, path=None,
                 unlink_marker=False):
        # path 给定就绑在指定路径上：find_sockets 只认名字里带 vscode-ipc- 的 socket
        self.path = path or tempfile.mktemp(prefix='fake-window-', suffix='.sock')
        self.code = code
        self.body = body
        self.silent = silent
        self.unlink_marker = unlink_marker
        self.requests = []

        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self.path)
        self._srv.listen(8)
        self._srv.settimeout(5)

        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return          # 服务器关了

            try:
                with conn:
                    conn.settimeout(5)

                    msg = self._read(conn)
                    if msg is not None:
                        self.requests.append(msg)

                        # 假装用户把文件关了：窗口就是删 marker 来通知 CLI 的
                        if self.unlink_marker and msg.get('waitMarkerFilePath'):
                            try:
                                os.unlink(msg['waitMarkerFilePath'])
                            except OSError:
                                pass

                    if self.silent:
                        continue    # 连上就断，测"连不上"那条路

                    conn.sendall(self._reply())
            except OSError:
                pass

    @staticmethod
    def _read(conn):
        """读一个 HTTP 请求，返回解析后的 JSON（读不到返回 None）"""

        buf = b''

        while b'\r\n\r\n' not in buf:
            chunk = conn.recv(65536)
            if not chunk:
                return None
            buf += chunk

        head, _, body = buf.partition(b'\r\n\r\n')

        m = re.search(rb'content-length:\s*(\d+)', head, re.I)
        need = int(m.group(1)) if m else 0

        while len(body) < need:
            chunk = conn.recv(65536)
            if not chunk:
                break
            body += chunk

        try:
            return json.loads(body[:need].decode())
        except ValueError:
            return None

    def _reply(self):
        body = self.body.encode()
        head = ('HTTP/1.1 %d X\r\ncontent-type: application/json\r\n'
                'content-length: %d\r\n\r\n' % (self.code, len(body)))

        return head.encode() + body

    def close(self):
        self._srv.close()

        if os.path.exists(self.path):
            os.unlink(self.path)


class EditCase(unittest.TestCase):
    """公共环境：临时目录、假 CLI，以及跑 edit 的助手"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

        self.a = self._touch('a.txt')
        self.b = self._touch('b.txt')
        self.spaced = os.path.join(self.dir, 'probe dir')
        os.mkdir(self.spaced)
        self.spaced_file = self._touch(os.path.join('probe dir', 'a b.txt'))

        self.wins = []
        self.win = None
        self.cli_out = os.path.join(self.dir, 'cli-args.txt')
        self.fake_cli = self._fake_cli()

    def tearDown(self):
        for w in self.wins:
            w.close()

        self.tmp.cleanup()

    def add_window(self, **kw):
        """起一个假窗口并登记，tearDown 统一关"""

        w = FakeWindow(**kw)
        self.wins.append(w)

        return w

    def _touch(self, name):
        path = os.path.join(self.dir, name)

        with open(path, 'w') as f:
            f.write('x\n')

        return path

    def _fake_cli(self):
        """假 CLI：把收到的参数写进 $FAKE_CLI_OUT，再以 7 退出（好辨认）"""

        path = os.path.join(self.dir, 'fake-cli')

        with open(path, 'w') as f:
            f.write('#!/bin/sh\nprintf "%s" "$*" > "$FAKE_CLI_OUT"\nexit 7\n')

        os.chmod(path, 0o755)

        return path

    def run_edit(self, *args, hook=None, extra_env=None):
        env = dict(os.environ)
        env.pop(edit.IPC_HOOK, None)
        env['EDIT_CLI'] = self.fake_cli
        env['FAKE_CLI_OUT'] = self.cli_out
        env.update(extra_env or {})

        if hook is not None:
            env[edit.IPC_HOOK] = hook

        return subprocess.run([sys.executable, EDIT, *args], env=env,
                              capture_output=True, text=True, timeout=20)

    def open_msg(self, *args, **kw):
        """起假窗口，真发一次请求，返回窗口收到的报文"""

        self.win = self.add_window(**kw)
        proc = self.run_edit(*args, hook=self.win.path)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.win.requests,
                        '假窗口没收到请求（stderr: %s）' % proc.stderr)
        self.assertFalse(os.path.exists(self.cli_out), '不该回退到 CLI')

        return self.win.requests[-1]

    def cli_args(self):
        """假 CLI 收到的参数；没被调用过就是 None"""

        if not os.path.exists(self.cli_out):
            return None

        with open(self.cli_out) as f:
            return f.read()


class SocketOpenTest(EditCase):
    """能直连的那些参数 -> open 报文"""

    def test_plain_file(self):
        msg = self.open_msg(self.a)

        self.assertEqual(msg['fileURIs'], ['file://' + self.a])
        self.assertEqual(msg['gotoLineMode'], False)
        self.assertEqual(msg['folderURIs'], [])

    def test_goto_line(self):
        msg = self.open_msg(self.a + ':3')

        self.assertEqual(msg['fileURIs'], ['file://' + self.a + ':3'])
        self.assertEqual(msg['gotoLineMode'], True)

    def test_goto_line_col(self):
        msg = self.open_msg(self.a + ':3:5')

        self.assertEqual(msg['fileURIs'], ['file://' + self.a + ':3:5'])

    def test_flags(self):
        # -a 把目录加进工作区，所以那个用例走目录（self.dir）、落到 folderURIs；
        # 其余开关吃文件（self.a），落到 fileURIs
        for flag, field, target, key in (
                ('-r', 'forceReuseWindow', self.a, 'fileURIs'),
                ('--reuse-window', 'forceReuseWindow', self.a, 'fileURIs'),
                ('-n', 'forceNewWindow', self.a, 'fileURIs'),
                ('-a', 'addMode', self.dir, 'folderURIs')):
            with self.subTest(flag):
                msg = self.open_msg(flag, target)

                self.assertEqual(msg[field], True)
                self.assertEqual(msg[key], ['file://' + target])
                self.assertEqual(msg['fileURIs' if key == 'folderURIs' else 'folderURIs'], [])

    def test_diff(self):
        msg = self.open_msg('-d', self.a, self.b)

        self.assertEqual(msg['diffMode'], True)
        self.assertEqual(msg['fileURIs'],
                         ['file://' + self.a, 'file://' + self.b])

    def test_folder(self):
        """目录进 folderURIs，且路径里的空格要转义"""

        msg = self.open_msg(self.spaced)

        self.assertEqual(msg['folderURIs'],
                         ['file://' + self.spaced.replace(' ', '%20')])
        self.assertEqual(msg['fileURIs'], [])

    def test_uri_encoding(self):
        msg = self.open_msg(self.spaced_file)

        self.assertEqual(msg['fileURIs'],
                         ['file://' + self.spaced_file.replace(' ', '%20')])

    def test_shape(self):
        """固定字段：remote-cli 发出来的也就是这几个"""

        msg = self.open_msg(self.a)

        self.assertEqual(msg['type'], 'open')
        self.assertEqual(msg['mergeMode'], False)
        self.assertEqual(msg['addMode'], False)
        self.assertEqual(msg['forceNewWindow'], False)


class GotoTest(EditCase):
    """-g / --goto 被忽略：行号只认位置参数写法（报文见 open-goto-short）"""

    def test_forms(self):
        """空格写法按位置参数处理：等价，且 :3 不被转义成 %3A"""

        want = ['file://' + self.a + ':3']

        for args in (['-g', self.a + ':3'],
                     ['--goto', self.a + ':3']):
            with self.subTest(args):
                msg = edit.open_request(args)

                self.assertEqual(msg['fileURIs'], want)
                self.assertEqual(msg['gotoLineMode'], True)

    def test_without_line(self):
        """取值没有行号：就是个普通文件（-g 不带来任何东西）"""

        msg = edit.open_request(['-g', self.a])

        self.assertEqual(msg['fileURIs'], ['file://' + self.a])
        self.assertEqual(msg['gotoLineMode'], False)

    def test_flag_is_ignored(self):
        """-g / --goto 不消费参数、也不留下 token：后面是选项就等于没有它"""

        self.assertEqual(edit.normalize(['-g']), [])
        self.assertEqual(edit.normalize(['--goto']), [])
        self.assertEqual(edit.normalize(['-g', '-r', self.a + ':3']),
                         [('opt', '-r', 'forceReuseWindow', []),
                          ('goto', self.a, '3', None)])

        for args in (['-g'], ['-g', '-r'], ['-r', '-g']):
            with self.subTest(args):
                self.assertIsNone(edit.open_request(args))

    def test_inline_form_is_not_special_cased(self):
        """--goto=X / -g=X 不特判：跟别的"不认识的选项"一样交给 CLI"""

        for args in (['--goto=-r'], ['--goto='], ['-g=' + self.a]):
            with self.subTest(args):
                self.assertEqual(edit.normalize(args), [('other', args[0])])

        self.assertIsNone(edit.open_request(['--goto=' + self.a + ':3']))

    def test_mixes_with_flags(self):
        msg = edit.open_request(['-r', '-g', self.a + ':3'])

        self.assertEqual(msg['forceReuseWindow'], True)
        self.assertEqual(msg['fileURIs'], ['file://' + self.a + ':3'])

    def test_sent_to_window(self):
        """端到端：真发给假窗口，不回退 CLI"""

        msg = self.open_msg('-g', self.a + ':3')

        self.assertEqual(msg['fileURIs'], ['file://' + self.a + ':3'])
        self.assertEqual(msg['gotoLineMode'], True)


class MergeTest(EditCase):
    """-m / --merge：吃 4 个路径（path1 path2 base result），见 open-merge-short"""

    def test_forms(self):
        """-m 与 --merge 等价：4 个路径原样进 fileURIs，并置 mergeMode"""

        want = ['file://' + p for p in (self.a, self.b, self.a, self.b)]

        for flag in ('-m', '--merge'):
            with self.subTest(flag):
                msg = edit.open_request([flag, self.a, self.b, self.a, self.b])

                self.assertEqual(msg['fileURIs'], want)
                self.assertEqual(msg['mergeMode'], True)
                self.assertEqual(msg['diffMode'], False)

    def test_relative_becomes_absolute(self):
        """相对路径按 cwd 解成绝对路径 —— CLI 也是这么发的（capture 里试过）"""

        msg = edit.open_request(['-m', 'a', 'b', 'base', 'result'])

        self.assertEqual(msg['fileURIs'],
                         ['file://' + os.path.join(os.getcwd(), n)
                          for n in ('a', 'b', 'base', 'result')])

    def test_too_few_paths_rejected(self):
        """不足 4 个路径：normalize 直接抛 NormalizeError（不交回 CLI）"""

        for args in (['-m'], ['-m', self.a], ['-m', self.a, self.b],
                     ['-m', self.a, self.b, self.a]):
            with self.subTest(args):
                with self.assertRaises(edit.NormalizeError):
                    edit.open_request(args)

    def test_value_is_option_rejected(self):
        """4 个取值里混进一个选项：同样抛 NormalizeError"""

        with self.assertRaises(edit.NormalizeError):
            edit.open_request(['-m', self.a, '-r', self.b, self.a])

    def test_mixes_with_flags(self):
        msg = edit.open_request(['-r', '-m', self.a, self.b, self.a, self.b])

        self.assertEqual(msg['forceReuseWindow'], True)
        self.assertEqual(msg['mergeMode'], True)
        self.assertEqual(msg['fileURIs'],
                         ['file://' + p for p in (self.a, self.b, self.a, self.b)])

    def test_wait_marker(self):
        """--wait -m …：4 个路径也算"有文件"，带上 marker 就能直连"""

        msg = edit.open_request(['--wait', '-m', self.a, self.b, self.a, self.b], '/m')

        self.assertEqual(msg['waitMarkerFilePath'], '/m')
        self.assertEqual(msg['mergeMode'], True)

    def test_sent_to_window(self):
        """端到端：真发给假窗口，不回退 CLI"""

        msg = self.open_msg('-m', self.a, self.b, self.a, self.b)

        self.assertEqual(msg['mergeMode'], True)
        self.assertEqual(msg['fileURIs'],
                         ['file://' + p for p in (self.a, self.b, self.a, self.b)])


class CliArgvTest(EditCase):
    """CLI 后端：同一份 token 按 kind 翻译成不同的命令行"""

    def test_goto_per_kind(self):
        """行号：code 插 --goto，vim 用 +行号 前置，认不出的只传文件"""

        arg = 'a.txt:12'

        self.assertEqual(edit.cli_argv([arg], edit.CLI_KIND_CODE), ['--goto', arg])
        self.assertEqual(edit.cli_argv([arg], edit.CLI_KIND_VIM), ['+12', 'a.txt'])
        self.assertEqual(edit.cli_argv([arg], None), ['a.txt'])

    def test_column_per_kind(self):
        """列号：nano 用逗号、emacs 系用冒号、vim 不带（只有 vim 不带列）"""

        arg = 'a.txt:12:3'

        self.assertEqual(edit.cli_argv([arg], edit.CLI_KIND_CODE), ['--goto', arg])
        self.assertEqual(edit.cli_argv([arg], edit.CLI_KIND_VIM), ['+12', 'a.txt'])
        self.assertEqual(edit.cli_argv([arg], edit.CLI_KIND_NANO), ['+12,3', 'a.txt'])
        self.assertEqual(edit.cli_argv([arg], edit.CLI_KIND_EMACS), ['+12:3', 'a.txt'])
        self.assertEqual(edit.cli_argv([arg], None), ['a.txt'])

    def test_column_with_goto_flag(self):
        """-g 的取值带列：走位置参数那套，列号照样翻出来"""

        self.assertEqual(edit.cli_argv(['-g', 'a.txt:12:3'], edit.CLI_KIND_NANO),
                         ['+12,3', 'a.txt'])
        self.assertEqual(edit.cli_argv(['--goto', 'a.txt:12:3'], edit.CLI_KIND_EMACS),
                         ['+12:3', 'a.txt'])

    def test_token_shape_guard(self):
        """形状外的 token 直接炸：token 联合是穷尽的，漏一种就该在这儿暴露

        故意塞一个形状不对的 token —— 两处都得 ignore 类型检查，因为要测的正是
        "运行期真收到怪形状"时 case _ 有没有兜住。
        """

        bogus = [('bogus', 'x', 'y')]

        with self.assertRaises(AssertionError):
            edit.to_argv(bogus, edit.CLI_KIND_CODE)      # type: ignore[arg-type]

        with self.assertRaises(AssertionError):
            edit.to_msg(bogus)                           # type: ignore[arg-type]

    def test_plus_kinds(self):
        """nano / emacs / emacsclient 各成一类，行号写法与 vim 相同（+N 前置）"""

        for name, kind in (('nano', edit.CLI_KIND_NANO),
                           ('emacs', edit.CLI_KIND_EMACS),
                           ('emacsclient', edit.CLI_KIND_EMACS)):
            with self.subTest(name):
                self.assertEqual(edit.cli_kind('/usr/bin/' + name), kind)
                self.assertEqual(edit.cli_argv(['a.txt:12'], kind), ['+12', 'a.txt'])
                self.assertEqual(edit.cli_argv(['-g', 'a.txt:12'], kind),
                                 ['+12', 'a.txt'])
                self.assertEqual(edit.cli_argv(['--wait', 'a.txt'], kind), ['a.txt'])

    def test_goto_flag_is_ignored(self):
        """-g / --goto 被忽略：code 系照样插入自己的 --goto"""

        for args in (['-g', 'a.txt:12'], ['--goto', 'a.txt:12']):
            with self.subTest(args):
                self.assertEqual(edit.cli_argv(args, edit.CLI_KIND_CODE),
                                 ['--goto', 'a.txt:12'])

        # 内联写法不特判：原样交给 CLI
        self.assertEqual(edit.cli_argv(['--goto=a.txt:12'], edit.CLI_KIND_CODE),
                         ['--goto=a.txt:12'])

    def test_goto_flag_translated_for_vim(self):
        """vim 系不认 -g：按 +行号 翻一遍（vim -g 是启动 GUI，会 E25 报错退出 2）"""

        for args in (['-g', 'a.txt:12'], ['--goto', 'a.txt:12']):
            with self.subTest(args):
                self.assertEqual(edit.cli_argv(args, edit.CLI_KIND_VIM),
                                 ['+12', 'a.txt'])

        self.assertEqual(edit.cli_argv(['--goto=a.txt:12'], edit.CLI_KIND_VIM),
                         ['--goto=a.txt:12'])

    def test_goto_flag_without_line(self):
        """-g 的取值没有行号：只剩文件（不能把文件一起丢了）"""

        for kind in (edit.CLI_KIND_VIM, edit.CLI_KIND_NANO, edit.CLI_KIND_EMACS, None):
            with self.subTest(kind):
                self.assertEqual(edit.cli_argv(['-g', 'a.txt'], kind), ['a.txt'])
                self.assertEqual(edit.cli_argv(['--goto', 'a.txt'], kind), ['a.txt'])

    def test_many_targets_each_get_their_own_goto(self):
        """多个目标各插一份 --goto：实测 CLI 的 -g 可重复，报文是累加的"""

        args = ['a.txt:3', '-g', 'b.txt:9']

        self.assertEqual(edit.cli_argv(args, edit.CLI_KIND_VIM),
                         ['+3', 'a.txt', '+9', 'b.txt'])
        self.assertEqual(edit.cli_argv(args, edit.CLI_KIND_CODE),
                         ['--goto', 'a.txt:3', '--goto', 'b.txt:9'])

    def test_unknown_options_keep_their_place(self):
        """认不出的原样透传，而且位置不变（回退时交给 CLI 的就是它）"""

        self.assertEqual(
            edit.cli_argv(['--locale', 'zh-cn', '-r', 'a.txt:3'], edit.CLI_KIND_CODE),
            ['--locale', 'zh-cn', '-r', '--goto', 'a.txt:3'])

    def test_abspath_only_for_code(self):
        """存在的路径：code 系转绝对（remote-cli 是代理），vim 系保持相对"""

        rel = os.path.relpath(self.a)

        self.assertEqual(edit.cli_argv([rel], edit.CLI_KIND_CODE), [self.a])
        self.assertEqual(edit.cli_argv([rel], edit.CLI_KIND_VIM), [rel])

    def test_wait_dropped_unless_code(self):
        self.assertEqual(edit.cli_argv(['--wait', self.a], edit.CLI_KIND_VIM), [self.a])
        self.assertEqual(edit.cli_argv(['-w', self.a], None), [self.a])

    def test_code_switches_dropped(self):
        """-r / -n / -a：非 code 系各有别解（vim -r 恢复交换文件、nano -n 只写不读…），一律摘掉"""

        for kind in (edit.CLI_KIND_VIM, edit.CLI_KIND_NANO, edit.CLI_KIND_EMACS, None):
            for flag in ('-r', '-n', '-a',
                         '--reuse-window', '--new-window', '--add'):
                with self.subTest((kind, flag)):
                    self.assertEqual(edit.cli_argv([flag, self.a], kind), [self.a])

    def test_diff_kept_for_code_and_vim(self):
        """-d：code 系和 vim 都是 diff 模式（等价，保留）；nano / emacs / 认不出的摘掉"""

        args = ['-d', self.a, self.b]

        self.assertEqual(edit.cli_argv(args, edit.CLI_KIND_CODE), args)
        self.assertEqual(edit.cli_argv(args, edit.CLI_KIND_VIM), args)

        for kind in (edit.CLI_KIND_NANO, edit.CLI_KIND_EMACS, None):
            with self.subTest(kind):
                self.assertEqual(edit.cli_argv(args, kind), [self.a, self.b])

    def test_merge_keeps_its_paths(self):
        """-m：合并没有等价物 —— 开关丢掉，四个路径照开（不能把文件一起丢了）"""

        args = ['-m', self.a, self.b, self.a, self.b]
        paths = [self.a, self.b, self.a, self.b]

        self.assertEqual(edit.cli_argv(args, edit.CLI_KIND_CODE), args)

        for kind in (edit.CLI_KIND_VIM, edit.CLI_KIND_NANO, edit.CLI_KIND_EMACS, None):
            with self.subTest(kind):
                self.assertEqual(edit.cli_argv(args, kind), paths)

    def test_literal_after_dashdash(self):
        self.assertEqual(edit.cli_argv(['--', '-w', 'a.txt:3'], edit.CLI_KIND_CODE),
                         ['--', '-w', 'a.txt:3'])

    def test_future_remote_cli_like_code(self):
        """remote-cli 里的新产品名也按 code 系：行号翻成 --goto"""

        install = os.path.join(self.dir, 'future-ide')
        cli_dir = os.path.join(install, 'bin', 'remote-cli')
        os.makedirs(cli_dir)
        cli = os.path.join(cli_dir, 'future-code')

        for path in (cli, os.path.join(install, 'node')):
            with open(path, 'w'):
                pass
            os.chmod(path, 0o755)

        kind = edit.cli_kind(cli)
        self.assertEqual(kind, edit.CLI_KIND_CODE)

        arg = 'a.txt:12:3'
        self.assertEqual(edit.cli_argv(['-g', arg], kind), ['--goto', arg])


class CliKindTest(EditCase):
    """认 CLI 是哪一类：basename 查表 + `<安装目录>/bin/remote-cli` 结构兜底

    结构兜底要求"上两级有可执行的 node"（防误判，见 NOTES）。find_remote_cli 复用
    同一个判据（have_remote_cli），所以一起测。
    """

    def make_install(self, product='future-code', node=True, mode=0o755, name='ide'):
        """造 server 端安装目录，返回 <…>/bin/remote-cli/<产品>

        node=False 干脆不放；mode 给 0o644 就是造一个不可执行的。
        """

        install = os.path.join(self.dir, name)
        cli = os.path.join(install, 'bin', 'remote-cli', product)
        os.makedirs(os.path.dirname(cli), exist_ok=True)

        with open(cli, 'w'):
            pass
        os.chmod(cli, 0o755)

        if node:
            with open(os.path.join(install, 'node'), 'w'):
                pass
            os.chmod(os.path.join(install, 'node'), mode)

        return cli

    def test_structure_without_node_is_unknown(self):
        """结构对但没 node：不当 code 系（判据是防误判，不能只看目录名）"""

        cli = self.make_install(node=False)

        self.assertFalse(edit.have_remote_cli(os.path.dirname(cli)))
        self.assertIsNone(edit.cli_kind(cli))
        self.assertEqual(edit.cli_argv(['-g', 'a.txt:12:3'], None), ['a.txt'])

    def test_node_must_be_executable(self):
        cli = self.make_install(mode=0o644)

        self.assertFalse(edit.have_remote_cli(os.path.dirname(cli)))
        self.assertIsNone(edit.cli_kind(cli))

    def test_have_remote_cli_needs_the_dir_name(self):
        """目录名不是 remote-cli（哪怕上两级真有 node）：不认"""

        self.make_install()
        other = os.path.join(self.dir, 'ide', 'bin', 'not-remote-cli')
        os.makedirs(other)

        for d in (other, os.path.join(self.dir, 'ide'),
                  os.path.join(self.dir, 'ide', 'bin'), self.dir):
            with self.subTest(d):
                self.assertFalse(edit.have_remote_cli(d))

    def test_basename_wins_over_structure(self):
        """表里认识的名字优先：remote-cli 结构里的 vim 还是 vim"""

        cli = self.make_install(product='vim')

        self.assertEqual(edit.cli_kind(cli), edit.CLI_KIND_VIM)

    def test_unknown_name_outside_structure(self):
        cli = self._touch('weird-editor')
        os.chmod(cli, 0o755)

        self.assertIsNone(edit.cli_kind(cli))

    def test_find_remote_cli(self):
        """PATH 里有 remote-cli 且有 hook：就用它"""

        cli = self.make_install()

        with patch.dict(os.environ, {edit.IPC_HOOK: '/tmp/fake.sock',
                                     'PATH': os.path.dirname(cli)}, clear=True):
            self.assertEqual(edit.find_remote_cli(), [cli])

    def test_find_remote_cli_needs_hook(self):
        """没有 VSCODE_IPC_HOOK_CLI 就不找（remote-cli 缺 hook 自己会报错）"""

        cli = self.make_install()

        with patch.dict(os.environ, {'PATH': os.path.dirname(cli)}, clear=True):
            self.assertIsNone(edit.find_remote_cli())

    def test_find_remote_cli_skips_dir_without_node(self):
        """PATH 里那个没 node 的不算，继续往后找（和 cli_kind 同一判据）"""

        bad = self.make_install(node=False, name='bad-ide')
        good = self.make_install(name='good-ide')
        path = os.pathsep.join((os.path.dirname(bad), os.path.dirname(good)))

        with patch.dict(os.environ, {edit.IPC_HOOK: '/tmp/fake.sock',
                                     'PATH': path}, clear=True):
            self.assertEqual(edit.find_remote_cli(), [good])

    def test_is_self_cli(self):
        """edit 解析后等于自身：is_self_cli 认得出；别的 CLI 认不出"""

        self.assertTrue(edit.is_self_cli(edit.EDIT_SELF))
        self.assertTrue(edit.is_self_cli(EDIT))            # 脚本/软链本身
        self.assertFalse(edit.is_self_cli('/usr/bin/vim'))

    def test_find_env_cli_skips_self(self):
        """$VISUAL=edit（自身）时跳过，落到 $EDITOR"""

        with patch.dict(os.environ, {'VISUAL': EDIT, 'EDITOR': self.fake_cli}):
            self.assertEqual(edit.find_env_cli(), [self.fake_cli])

    def test_find_env_cli_self_only_returns_none(self):
        """只有 $VISUAL=edit、没有 $EDITOR：自引用被跳过，返回 None

        交给 find_cli 的兜底，而不是把自身当编辑器无限递归。
        """

        with patch.dict(os.environ, {'VISUAL': EDIT}, clear=True):
            self.assertIsNone(edit.find_env_cli())


class CodeLikeCliTest(EditCase):
    """CODE_LIKE 里每个名字都按 code 系：按 basename 分类、按名字能从 PATH 找到"""

    def make_fake_cli(self, name):
        bindir = os.path.join(self.dir, 'bin', name)
        os.makedirs(bindir)
        cli = os.path.join(bindir, name)

        with open(cli, 'w') as f:
            f.write('#!/bin/sh\nprintf "%s" "$*" > "$FAKE_CLI_OUT"\nexit 7\n')
        os.chmod(cli, 0o755)

        return bindir, cli

    def test_kind(self):
        """CODE_LIKE 及别名都归 code 系，行号写 --goto"""

        for name, kind in edit.CLI_KIND.items():
            if kind != edit.CLI_KIND_CODE:
                continue

            with self.subTest(name):
                self.assertEqual(edit.cli_kind('/usr/bin/' + name),
                                 edit.CLI_KIND_CODE)

        self.assertEqual(edit.cli_argv(['a.txt:12:3'], edit.CLI_KIND_CODE),
                         ['--goto', 'a.txt:12:3'])

    def test_find_path_cli(self):
        """CODE_LIKE 里每个名字都能按名字在 PATH 里找到"""

        for name in edit.CODE_LIKE:
            with self.subTest(name):
                bindir, cli = self.make_fake_cli(name)

                with patch.dict(os.environ, {'PATH': bindir}, clear=True):
                    self.assertEqual(edit.find_path_cli(), [cli])

    def test_find_path_cli_prefers_gui(self):
        """EDIT_GUI 点名的 CLI 先试，哪怕它在 CODE_LIKE 里排得靠后"""

        preferred = edit.CODE_LIKE[1]
        first, cli = self.make_fake_cli(preferred)
        second, _ = self.make_fake_cli(edit.CODE_LIKE[0])

        with patch.dict(os.environ, {edit.EDIT_GUI: preferred,
                                     'PATH': first + os.pathsep + second}, clear=True):
            self.assertEqual(edit.find_path_cli(), [cli])

    def test_find_path_cli_gui_not_found_continues(self):
        """EDIT_GUI 点名的不在 PATH 里：照 CODE_LIKE 顺序继续，不报错"""

        bindir, cli = self.make_fake_cli(edit.CODE_LIKE[0])

        with patch.dict(os.environ, {edit.EDIT_GUI: edit.CODE_LIKE[-1],
                                     'PATH': bindir}, clear=True):
            self.assertEqual(edit.find_path_cli(), [cli])

    def test_find_path_cli_accepts_alias(self):
        """EDIT_GUI 也收 code 系别名（trae / buddy / qoder），不再只认 CODE_LIKE"""

        first, cli = self.make_fake_cli('trae')
        second, _ = self.make_fake_cli(edit.CODE_LIKE[0])

        with patch.dict(os.environ, {edit.EDIT_GUI: 'trae',
                                     'PATH': first + os.pathsep + second}, clear=True):
            self.assertEqual(edit.find_path_cli(), [cli])

    def test_find_path_cli_logs_gui_preference(self):
        """--debug 能看出 EDIT_GUI 是否设置：点名了写进日志，没设 / 认不出不写"""

        bindir, _ = self.make_fake_cli(edit.CODE_LIKE[0])

        with patch.dict(os.environ, {'PATH': bindir}, clear=True):
            with self.assertNoLogs(edit.logger, level='DEBUG'):
                edit.find_path_cli()

        with patch.dict(os.environ, {edit.EDIT_GUI: '/bin/true -n',
                                     'PATH': bindir}, clear=True):
            with self.assertLogs(edit.logger, level='DEBUG') as logs:
                edit.find_path_cli()
            self.assertTrue(any('不是 code 系 CLI，忽略' in m for m in logs.output))

        with patch.dict(os.environ, {edit.EDIT_GUI: 'buddy',
                                     'PATH': bindir}, clear=True):
            with self.assertLogs(edit.logger, level='DEBUG') as logs:
                edit.find_path_cli()
            self.assertTrue(any('EDIT_GUI=buddy，PATH 里优先试它' in m
                                for m in logs.output))

    def test_find_path_cli_ignores_unknown_gui(self):
        """EDIT_GUI 不是 code 系 CLI 名：忽略，不当成路径或参数"""

        bindir, cli = self.make_fake_cli(edit.CODE_LIKE[0])

        with patch.dict(os.environ, {edit.EDIT_GUI: '/bin/true -n',
                                     'PATH': bindir}, clear=True):
            self.assertEqual(edit.find_path_cli(), [cli])

    def test_find_cli_gui_skips_editor(self):
        """EDIT_GUI 开着：$EDITOR 不再参与，没有 code 系 CLI 就是 None"""

        with patch.dict(os.environ, {edit.EDIT_GUI: '1',
                                     edit.EDIT_CLI: '',
                                     'VISUAL': '', 'EDITOR': '/bin/true',
                                     'PATH': ''}, clear=True):
            self.assertIsNone(edit.find_cli())

    def test_find_cli_gui_skips_vim_fallback(self):
        """EDIT_GUI 开着：PATH 里只有 vim 也不算，宁可不找到"""

        bindir, _ = self.make_fake_cli('vim')

        with patch.dict(os.environ, {edit.EDIT_GUI: '1',
                                     edit.EDIT_CLI: '',
                                     'VISUAL': '', 'EDITOR': '',
                                     'PATH': bindir}, clear=True):
            self.assertIsNone(edit.find_cli())

    def test_find_cli_gui_off_keeps_editor(self):
        """EDIT_GUI=0 算关（同 EDIT_DEBUG）：照旧退回 $EDITOR"""

        with patch.dict(os.environ, {edit.EDIT_GUI: '0',
                                     edit.EDIT_CLI: '',
                                     'VISUAL': '', 'EDITOR': '/bin/true',
                                     'PATH': ''}, clear=True):
            self.assertEqual(edit.find_cli(), ['/bin/true'])

    def test_cli_path_goto(self):
        """按名字点名（EDIT_CLI）时，带行号的文件交出去仍是 --goto"""

        for name in edit.CODE_LIKE:
            with self.subTest(name):
                bindir, _ = self.make_fake_cli(name)
                proc = self.run_edit(self.a + ':12:3', extra_env={
                    'EDIT_CLI': name,
                    'PATH': bindir + os.pathsep + os.environ.get('PATH', ''),
                })

                self.assertEqual(proc.returncode, 7, proc.stderr)   # 假 CLI 退 7 = 真被调用
                self.assertEqual(self.cli_args(), '--goto ' + self.a + ':12:3')


class TerminalCliTest(EditCase):
    """桌面端按 __CFBundleIdentifier 认终端宿主；EDIT_CLI 显式点名仍然优先"""

    def fake_named_cli(self, name):
        bindir = os.path.join(self.dir, name)
        os.mkdir(bindir)
        cli = os.path.join(bindir, name)

        with open(cli, 'w') as f:
            f.write('#!/bin/sh\nexit 7\n')
        os.chmod(cli, 0o755)

        return bindir, cli

    def test_bundles(self):
        """四家桌面端的 bundle id 都认得出来，认不出（含 TERM_PROGRAM=vscode）就是 None"""

        for bundle, name in (('com.microsoft.VSCode', 'code'),
                             ('com.tencent.codebuddycn', 'buddycn'),
                             ('cn.trae.app', 'trae-cn'),
                             ('com.aliyun.lingma.ide', 'qoder-cn')):
            with self.subTest(bundle):
                self.assertEqual(edit.terminal_cli({'__CFBundleIdentifier': bundle}), name)

        self.assertIsNone(edit.terminal_cli({'TERM_PROGRAM': 'vscode'}))

    def test_find_terminal_cli(self):
        """宿主的 CLI 在 PATH 里：用它"""

        bindir, cli = self.fake_named_cli('trae-cn')

        with patch.dict(os.environ, {'__CFBundleIdentifier': 'cn.trae.app',
                                     'PATH': bindir}, clear=True):
            self.assertEqual(edit.find_terminal_cli(), [cli])

    def test_find_terminal_cli_needs_path(self):
        """认出了宿主但 PATH 里没有同名 CLI：None，交给后面几级"""

        with patch.dict(os.environ, {'__CFBundleIdentifier': 'cn.trae.app',
                                     'PATH': ''}, clear=True):
            self.assertIsNone(edit.find_terminal_cli())

    def test_user_cli_wins_over_terminal(self):
        """EDIT_CLI 显式点名时宿主识别不参与（哪怕 PATH 里有宿主的 CLI）"""

        bindir, _ = self.fake_named_cli('trae-cn')

        with patch.dict(os.environ, {edit.EDIT_CLI: self.fake_cli,
                                     '__CFBundleIdentifier': 'cn.trae.app',
                                     'PATH': bindir}, clear=True):
            self.assertEqual(edit.find_cli(), [self.fake_cli])

    def test_gui_does_not_override_terminal(self):
        """EDIT_GUI 只调 PATH 兜底顺序，终端宿主识别仍优先"""

        hostdir, host = self.fake_named_cli('trae-cn')
        guidir, _ = self.fake_named_cli(edit.CODE_LIKE[-1])

        with patch.dict(os.environ, {edit.EDIT_GUI: edit.CODE_LIKE[-1],
                                     '__CFBundleIdentifier': 'cn.trae.app',
                                     'PATH': hostdir + os.pathsep + guidir}, clear=True):
            self.assertEqual(edit.find_cli(), [host])


class DryRunTest(EditCase):
    """--dry-run：能直连时打 JSON，翻不了时打命令行"""

    def test_socket_json(self):
        self.win = self.add_window()
        proc = self.run_edit('--dry-run', self.a, hook=self.win.path)

        self.assertEqual(proc.returncode, 0, proc.stderr)

        head, _, rest = proc.stdout.strip().partition(' ')
        self.assertEqual(head, 'socket')

        sock, _, payload = rest.partition(' ')
        self.assertEqual(sock, self.win.path)
        self.assertEqual(json.loads(payload)['fileURIs'], ['file://' + self.a])
        self.assertEqual(self.win.requests, [], '--dry-run 不该真的发请求')

    def test_goto_is_direct(self):
        """-g 现在能直连：--dry-run 打的是报文，不是命令行"""

        self.win = self.add_window()
        proc = self.run_edit('--dry-run', '-g', self.a + ':3', hook=self.win.path)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        head, _, rest = proc.stdout.strip().partition(' ')
        self.assertEqual(head, 'socket')

        payload = json.loads(rest.partition(' ')[2])
        self.assertEqual(payload['fileURIs'], ['file://' + self.a + ':3'])
        self.assertEqual(payload['gotoLineMode'], True)
        self.assertEqual(self.win.requests, [])

    def test_cli_line(self):
        """没有 socket 时交回 CLI：判不出是哪一类就不认行号，只传文件"""

        proc = self.run_edit('--dry-run', '-g', self.a + ':3')

        self.assertEqual(proc.stdout.split()[0], self.fake_cli)
        self.assertEqual(proc.stdout.split()[1:], [self.a])

    def test_cli_line_code_kind(self):
        """假 CLI 改叫 buddycn（判成 code 系）：按 code 的写法插 --goto"""

        code_cli = os.path.join(self.dir, 'buddycn')

        with open(code_cli, 'w') as f:
            f.write('#!/bin/sh\nprintf "%s" "$*" > "$FAKE_CLI_OUT"\nexit 7\n')

        os.chmod(code_cli, 0o755)
        self.fake_cli = code_cli

        proc = self.run_edit('--dry-run', '-g', self.a + ':3')

        self.assertEqual(proc.stdout.split(),
                         [code_cli, '--goto', self.a + ':3'])


class FallbackTest(EditCase):
    """socket 不行时：换个通道（$EDITOR 那种 CLI）或者干脆退出"""

    def assert_fell_back(self, proc, why):
        self.assertIn(why, proc.stderr)                 # 说清为什么没直连
        self.assertIn('改用', proc.stderr)
        self.assertEqual(proc.returncode, 7)            # 假 CLI 的退出码
        self.assertEqual(self.cli_args(), self.a)       # 假 CLI 真被调用了

    def test_http_500(self):
        self.win = self.add_window(code=500, body='boom')

        self.assert_fell_back(self.run_edit(self.a, hook=self.win.path),
                              '窗口不认这条报文')

    def test_window_closes(self):
        self.win = self.add_window(silent=True)

        self.assert_fell_back(self.run_edit(self.a, hook=self.win.path),
                              '窗口 socket 连不上')

    def test_code_cli_is_not_a_fallback(self):
        """code 系 CLI 走同一个 socket：不是"换通道"，所以不兜底、如实退出"""

        cli = os.path.join(self.dir, 'buddycn')

        with open(cli, 'w') as f:
            f.write('#!/bin/sh\nprintf "%s" "$*" > "$FAKE_CLI_OUT"\nexit 7\n')

        os.chmod(cli, 0o755)

        win = self.add_window(code=500, body='boom')
        proc = self.run_edit(self.a, hook=win.path, extra_env={'EDIT_CLI': cli})

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn('窗口不认这条报文', proc.stderr)
        self.assertIsNone(self.cli_args(), '不该起 node')

    def test_untranslatable_args(self):
        """--wait / 无参数 / 没有 socket：一律交给 CLI（不足 4 路径的 -m 现在直接报错，不在这列）"""

        for args in (['--wait', self.a], []):
            with self.subTest(args):
                proc = self.run_edit(*args)

                self.assertEqual(proc.returncode, 7, proc.stderr)
                self.assertNotIn('改用', proc.stderr)   # 没失败过，不用解释


    def test_visual_self_falls_back_to_editor(self):
        """回归：$VISUAL=edit 指向自身时不能无限自递归

        清掉 PATH 和 EDIT_CLI，让 find_cli 只能走到 $EDITOR：VISUAL 是自引用、
        被跳过，最终落到 $EDITOR（假 CLI）。修复前的 bug 会让 edit 把自己 exec
        出去无限循环，subprocess 会超时失败（而不是干净退出 7）。
        """

        proc = self.run_edit(
            self.a,
            extra_env={'VISUAL': EDIT, 'EDITOR': self.fake_cli,
                       'EDIT_CLI': '', 'PATH': ''},
        )

        self.assertEqual(proc.returncode, 7, proc.stderr)   # 假 CLI 退 7 = 没卡死
        self.assertEqual(self.cli_args(), self.a)            # 真落到 $EDITOR 上

    def test_visual_and_editor_both_self_exits(self):
        """$VISUAL 和 $EDITOR 都指向自身：两条都跳过，找不到 cli 就退出（不递归）"""

        proc = self.run_edit(
            self.a,
            extra_env={'VISUAL': EDIT, 'EDITOR': EDIT,
                       'EDIT_CLI': '', 'PATH': ''},
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)   # 找不到 cli 报错退出
        self.assertIn('找不到 cli', proc.stderr)
        self.assertIsNone(self.cli_args(), '不该回退到任何 CLI')

    def test_gui_only_without_cli_exits(self):
        """EDIT_GUI 开着又没有 code 系 CLI：报错说清跳过了 $EDITOR / vim"""

        proc = self.run_edit(
            self.a,
            extra_env={'EDIT_GUI': '1', 'EDITOR': '/bin/true',
                       'EDIT_CLI': '', 'PATH': ''},
        )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn('找不到 GUI cli', proc.stderr)
        self.assertIsNone(self.cli_args(), 'EDIT_GUI 开着不该回退到 $EDITOR')


    def test_from_opens_goto_via_socket(self):
        """--from 从日志行刮出 file:line，直连窗口时带 gotoLineMode 打开"""

        text = ('exec /home/dongjq/.local/bin/edit mvnw.cmd '
                '[/home/dongjq/work/edit/edit.py:3201 #main]')
        req = self.open_msg('--from', text)

        self.assertEqual(req['fileURIs'],
                         ['file:///home/dongjq/work/edit/edit.py:3201'])
        self.assertTrue(req['gotoLineMode'])

    def test_from_no_target_errors(self):
        proc = self.run_edit('--from', 'just some text no path')

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn('没从输入里认出', proc.stderr)

    def test_from_rejects_extra_args(self):
        proc = self.run_edit('--from', 'x', 'y.txt')

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn('不接受额外文件参数', proc.stderr)


class ReplyTest(EditCase):
    """三态结局：成功 / 被拒（404、500）/ 连不上

    后两种先说清原因，再按"换不换通道"决定：code 系 CLI 走的是同一个 socket（不兜底、
    直接退出），$EDITOR 那种 vim / nano 是另一个通道（照旧交回去）。见 reply_failure。
    """

    def code_cli(self):
        """假 CLI 改名 buddycn：cli_kind 判成 code 系（同一条 socket）"""

        path = os.path.join(self.dir, 'buddycn')

        with open(path, 'w') as f:
            f.write('#!/bin/sh\nprintf "%s" "$*" > "$FAKE_CLI_OUT"\nexit 7\n')

        os.chmod(path, 0o755)
        self.fake_cli = path

        return path

    def test_refused_with_code_cli_exits(self):
        """被拒 + code 系 CLI：同一个 socket 必然再失败一次，不该白起 node"""

        for code, body, why in ((404, 'Unknown message type: open', '版本'),
                                (500, 'Error while processing pipe request', '日志'),
                                (404, '', '版本'),            # 没正文也别只报个数字
                                (403, 'nope', '换个窗口')):   # 表里没有的码走通用句
            with self.subTest(code):
                if os.path.exists(self.cli_out):
                    os.unlink(self.cli_out)         # 上一次 subTest 的记录不算

                self.code_cli()
                win = self.add_window(code=code, body=body)
                proc = self.run_edit(self.a, hook=win.path)

                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn('窗口不认这条报文', proc.stderr)
                self.assertIn('HTTP %s' % code, proc.stderr)
                self.assertIn(why, proc.stderr)
                self.assertIsNone(self.cli_args(), '不该交给 CLI')

    def test_refused_keeps_the_body_text(self):
        self.code_cli()
        win = self.add_window(code=404, body='Unknown message type: open')
        proc = self.run_edit(self.a, hook=win.path)

        self.assertIn('Unknown message type: open', proc.stderr)

    def test_refused_with_plain_cli_falls_back(self):
        """被拒 + $EDITOR 那种 CLI：换个通道还有救，交回去并说清为什么"""

        win = self.add_window(code=500, body='boom')
        proc = self.run_edit(self.a, hook=win.path)

        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertIn('窗口不认这条报文', proc.stderr)
        self.assertIn('改用', proc.stderr)
        self.assertEqual(self.cli_args(), self.a)

    def test_unreachable_with_code_cli_exits(self):
        """连不上：说 errno 和下一步，别只说"连不上"（hook 指向死路径那种）"""

        self.code_cli()
        proc = self.run_edit(self.a, hook=os.path.join(self.dir, 'gone.sock'))

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn('窗口 socket 连不上', proc.stderr)
        self.assertIn('路径没了', proc.stderr)
        self.assertIn('edit --list', proc.stderr)
        self.assertIsNone(self.cli_args(), '不该交给 CLI')

    def test_silent_window_is_unreachable_not_refused(self):
        """连上就断（silent）：回复连 HTTP 头都没有 —— 归"连不上"，不是"被拒"，
        提示不能指向"版本不匹配"（实测踩过：空回复的 http_code 是 0）"""

        self.code_cli()
        win = self.add_window(silent=True)
        proc = self.run_edit(self.a, hook=win.path)

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn('窗口 socket 连不上', proc.stderr)
        self.assertIn('连上了却没回出完整回复', proc.stderr)
        self.assertNotIn('版本', proc.stderr)

    def test_unreachable_with_plain_cli_falls_back(self):
        win = self.add_window(silent=True)
        proc = self.run_edit(self.a, hook=win.path)

        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertIn('窗口 socket 连不上', proc.stderr)
        self.assertEqual(self.cli_args(), self.a)

    def test_no_hook_still_falls_back_silently(self):
        """对照：压根没有 hook（sock 为 None）交回 CLI，但一个字都不多打
        （git commit 的 stderr 不能被污染）"""

        proc = self.run_edit(self.a)

        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertEqual(proc.stderr, '')
        self.assertIsNotNone(self.cli_args())

    def test_wait_marker_is_cleaned_up_on_failure(self):
        """--wait 失败退出前先收掉临时 marker，别在 /tmp 留垃圾"""

        self.code_cli()
        win = self.add_window(code=500, body='boom')
        before = set(os.listdir('/tmp'))
        proc = self.run_edit('--wait', self.a, hook=win.path)
        after = set(os.listdir('/tmp'))

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(sorted(after - before), [])


class NoTargetTest(EditCase):
    """-a / -d / --wait 空着（没有目标）→ 直接提示退出，不交给 CLI"""

    def test_needs_target_options_error(self):
        for args, needle in (
            (('-d',), '需要2 个文件'),
            (('--diff',), '需要2 个文件'),
            (('-a',), '后面没有文件或目录'),
            (('--add',), '后面没有文件或目录'),
            (('--wait',), '后面没有文件或目录'),
            (('-w',), '后面没有文件或目录'),
            (('-r', '-d'), '需要2 个文件'),
        ):
            with self.subTest(args):
                proc = self.run_edit(*args)

                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn(needle, proc.stderr)
                self.assertIsNone(self.cli_args(), '不该交给 CLI')

    def test_has_target_is_fine(self):
        """有目标就不拦：-d 跟两个文件、--wait 跟一个文件、-a 跟目录"""

        for args in (['-d', self.a, self.b], ['--wait', self.a], ['-a', self.dir]):
            with self.subTest(args):
                proc = self.run_edit(*args)

                self.assertEqual(proc.returncode, 7, proc.stderr)   # 交给假 CLI
                self.assertNotIn('没有文件或目录', proc.stderr)

    def test_bare_and_window_flags_still_fall_back(self):
        """裸调用 / 只给 -r / -n / -g：照旧交给 CLI（code 系的开窗口/复用窗口有定义）"""

        for args in ([], ['-r'], ['--reuse-window'], ['-n'], ['-g']):
            with self.subTest(args):
                proc = self.run_edit(*args)

                self.assertEqual(proc.returncode, 7, proc.stderr)
                self.assertNotIn('没有文件或目录', proc.stderr)

    def test_unknown_token_counts_as_target(self):
        """-- 之后的字面量算"有东西"：交回 CLI 让它去理解，不能报错"""

        proc = self.run_edit('--', 'a.txt')

        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertNotIn('没有文件或目录', proc.stderr)

    def test_error_comes_before_picking_a_window(self):
        """判定在挑窗口之前：--interactive 不该让用户白挑一次"""

        proc = self.run_edit('--interactive', '-d')

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn('-d 需要2 个文件', proc.stderr)
        self.assertNotIn('Traceback', proc.stderr)

    def test_target_type_guards(self):
        """给了错类型目标也自己报错（不交给 CLI）：--wait 要文件"""

        # 误用：--wait 只有目录（文件编辑器才关得掉，目录没这说法）
        for args, needle in ((['--wait', self.dir], '后面得是文件'),):
            with self.subTest(args):
                proc = self.run_edit(*args)

                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn(needle, proc.stderr)
                self.assertIsNone(self.cli_args(), '不该交给 CLI')

    def test_add_takes_file_or_folder(self):
        """-a 不拦类型：上游 buddycn 的 --add 目录、文件都收（文件进 fileURIs，见 fixture
        open-add-file），所以 edit 也不预裁决 —— 照直连 / 回退 CLI 自己判"""

        for args in (['-a', self.a], ['-a', self.dir, self.a], ['--add', self.a]):
            with self.subTest(args):
                proc = self.run_edit(*args)

                self.assertEqual(proc.returncode, 7, proc.stderr)   # 没有 socket：交给假 CLI
                self.assertNotIn('Traceback', proc.stderr)
                self.assertNotIn('后面得是目录', proc.stderr)

    def test_add_lands_where_upstream_lands(self):
        """-a 的落位照上游：目录进 folderURIs、文件进 fileURIs（fixture open-add-mixed 同款）"""

        msg = self.open_msg('-a', self.dir, self.a)

        self.assertTrue(msg['addMode'])
        self.assertEqual(msg['folderURIs'], [edit.file_uri(self.dir)])
        self.assertEqual(msg['fileURIs'], [edit.file_uri(self.a)])

        # 有正确类型就放行：--wait 有文件、-a 有目录（混了别的也放行）
        for args in (['--wait', self.a], ['-a', self.dir], ['--wait', self.a, self.dir]):
            with self.subTest(args):
                proc = self.run_edit(*args)

                self.assertEqual(proc.returncode, 7, proc.stderr)   # 交给假 CLI
                self.assertNotIn('后面得是文件', proc.stderr)
                self.assertNotIn('后面得是目录', proc.stderr)


class WorkspaceTargetTest(EditCase):
    """.code-workspace 会被服务端改判成"打开工作区"：能开，但行号 / --wait / -d / -m / -a 都不成立"""

    def setUp(self):
        super().setUp()

        self.ws = self._touch('proj.code-workspace')
        self.upper = self._touch('Proj.Code-Workspace')       # 上游判据大小写敏感
        self.absent = os.path.join(self.dir, 'gone.code-workspace')

    def test_wait_on_workspace_exits(self):
        """--wait + 工作区文件：marker 没人删（wait_marker 无超时），原先是永久挂住"""

        for args in (['--wait', self.ws], ['-w', self.ws], ['--wait', self.absent]):
            with self.subTest(args):
                proc = self.run_edit(*args)

                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn('工作区文件，等不到"被关掉"', proc.stderr)
                self.assertIsNone(self.cli_args(), '不该交给 CLI')

    def test_goto_on_workspace_exits(self):
        """:行号 + 工作区文件：窗口会去找"名叫 x.code-workspace:3 的工作区"，打不开"""

        for arg in ('%s:3' % self.ws, '%s:3:5' % self.ws):
            with self.subTest(arg):
                proc = self.run_edit(arg)

                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn('工作区文件不支持 :行号', proc.stderr)
                self.assertIsNone(self.cli_args(), '不该交给 CLI')

    def test_diff_merge_add_on_workspace_exit(self):
        """diff / merge / -a 的目标会被改判成一个工作区，语义静默消失 —— 报错"""

        cases = (['-d', self.a, self.ws], ['--diff', self.ws, self.b],
                 ['-a', self.ws], ['-m', self.a, self.b, self.ws, self.a])

        for args in cases:
            with self.subTest(args):
                proc = self.run_edit(*args)

                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn('是工作区文件，不能当', proc.stderr)
                self.assertIsNone(self.cli_args(), '不该交给 CLI')

    def test_add_mode_message_says_directory(self):
        """-a 缺的是"目录"，提示要说准"""

        proc = self.run_edit('-a', self.ws)

        self.assertIn('加进工作区的目录', proc.stderr)

    def test_plain_open_goes_through(self):
        """光打开工作区是对的：照直连发，落在 fileURIs 里（服务端改判成 workspaceUri）"""

        msg = self.open_msg(self.ws)

        self.assertEqual(msg['fileURIs'], ['file://' + self.ws])
        self.assertEqual(msg['folderURIs'], [])
        self.assertEqual(msg['gotoLineMode'], False)

    def test_uppercase_is_treated_as_a_plain_file(self):
        """判据照抄上游（extname 严格小写）：.Code-Workspace 是普通文件，不拦"""

        msg = self.open_msg(self.upper)

        self.assertEqual(msg['fileURIs'], ['file://' + self.upper])

    def test_error_comes_before_picking_a_window(self):
        """和 -a/-d/--wait 空目标同一个位置：--interactive 不该让用户白挑一次"""

        proc = self.run_edit('--interactive', '--wait', self.ws)

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn('等不到"被关掉"', proc.stderr)
        self.assertNotIn('Traceback', proc.stderr)

    def test_wait_on_a_plain_file_still_works(self):
        """护栏只挑工作区：--wait 跟普通文件照旧走（这里没有窗口，交给 CLI）"""

        proc = self.run_edit('--wait', self.a)

        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertIsNotNone(self.cli_args())


_fixture_root = None


def fixture_root():
    """`<dir>` 的落地目录：整轮测试共用一个（含 proj 子目录），进程退出时清掉

    edit 用 os.path.isdir() 判"目录 vs 文件"，所以快照里那条 `-a <dir>/proj`
    要真的指向一个存在的目录，否则会被归成 file、与录制时的报文不符。
    """

    global _fixture_root

    if _fixture_root is None:
        _fixture_root = tempfile.mkdtemp(prefix='edit-fixture-')
        os.makedirs(os.path.join(_fixture_root, 'proj'))
        atexit.register(shutil.rmtree, _fixture_root, ignore_errors=True)

    return _fixture_root


def load_fixtures():
    """fixtures/protocol.json：真 CLI 发出来的报文快照（tools/capture_cli.py 抓的）

    录制时用的是本机真实路径（如 /tmp/proj），换台机器未必存在；`<dir>` 在加载时
    换成 fixture_root()，让"目录还是文件"只取决于快照本身，不取决于跑测试的机器。
    """

    with open(FIXTURES, encoding='utf-8') as f:
        return json.loads(f.read().replace(DIR_PLACEHOLDER, fixture_root()))


def status_body(workspace, authority='ssh-remote+7'):
    """假窗口答 status 时用的正文：JSON 字符串，里面含窗口自己的 argv

    probe_workspaces 就是从这行 'Process Argv: --remote …' 里抠 workspace 的。
    """

    return json.dumps('Process Argv:     --remote %s %s' % (authority, workspace))


def make_proc(root, windows):
    """造一个最小 /proc，让 find_sockets 能在假目录上跑

    windows: [(socket 路径, pid, 安装目录)]。安装目录里补上 node 与
    bin/remote-cli/buddycn —— find_sockets 的判据就是这两样的结构，
    所以假进程表只要结构对得上就够用了。
    """

    proc = os.path.join(root, 'proc')
    os.makedirs(os.path.join(proc, 'net'))

    lines = ['Num RefCount Protocol Flags Type St Inode Path']

    for n, (sock, pid, install) in enumerate(windows, 1):
        ino = 10000 + n
        # 照真实 /proc/net/unix 的行写：Path 在最后一列，前面的 Inode 要和
        # fd 里 socket:[inode] 对上
        lines.append('%016x: 00000002 00000000 00010000 0001 01 %d %s' %
                     (n, ino, sock))

        fd_dir = os.path.join(proc, str(pid), 'fd')
        os.makedirs(fd_dir)
        os.symlink('socket:[%d]' % ino, os.path.join(fd_dir, '7'))

        for path in (os.path.join(install, 'node'),
                     os.path.join(install, 'bin', 'remote-cli', 'buddycn')):
            os.makedirs(os.path.dirname(path), exist_ok=True)

            with open(path, 'w'):
                pass

            os.chmod(path, 0o755)

        os.symlink(os.path.join(install, 'node'), os.path.join(proc, str(pid), 'exe'))

    with open(os.path.join(proc, 'net', 'unix'), 'w') as f:
        f.write('\n'.join(lines) + '\n')

    return proc


class ProcCase(EditCase):
    """假 /proc + 假窗口：窗口发现、status 探测、--list / --init 的公共环境"""

    fzf = '0'                       # 默认关掉 fzf（FzfTest 直接 patch use_fzf）

    def setUp(self):
        super().setUp()
        self.sock1 = os.path.join(self.dir, 'vscode-ipc-1.sock')
        self.sock2 = os.path.join(self.dir, 'vscode-ipc-2.sock')
        self.install = os.path.join(self.dir, 'ide')
        self.cli_dir = os.path.join(self.install, 'bin', 'remote-cli')
        self.proc = make_proc(self.dir, [(self.sock1, '101', self.install),
                                         (self.sock2, '202', self.install)])

    def bind_at(self, path, when):
        """在 path 上 bind 一个"绑过就走"的 socket 文件，并把创建时间定成 when

        find_sockets 认窗口只看假 /proc，这些文件是为 mtime 存在的（排序用）。
        """

        s = socket.socket(socket.AF_UNIX)
        s.bind(path)
        s.close()
        os.utime(path, (when, when))

    def pin_created(self):
        """把两个假 socket 的创建时间钉死：sock1 更新 -> 编号 1 / 2 与命名一致

        候选按创建时间倒序（见 find_sockets），而两次 bind 往往落在同一个时钟 tick
        上、mtime 完全相同 —— 不钉住就退回路径序，断言会跟着时钟粒度飘。
        还没 bind 的那个（文件不存在）跳过，它会沉到最后。
        """

        for path, when in ((self.sock1, 1_700_000_000),     # 2023-11
                           (self.sock2, 1_600_000_000)):    # 2020-09
            if os.path.exists(path):
                os.utime(path, (when, when))

    def candidates(self):
        """用假 /proc 跑一次 find_sockets"""

        with patch.object(edit, 'PROC', self.proc):
            return edit.find_sockets()

    def run_main(self, *argv, hook=None, answer=None, extra_env=None):
        """进程内跑 main：返回 (stdout, stderr, 退出码)

        SystemExit 在这里接住（--init 报错、--interactive 取消都走它），
        否则测试只能靠 subprocess 才能看到退出码。
        extra_env 用来补几个变量（如 EDIT_CLI），其余照旧继承当前环境。
        """

        out, err = StringIO(), StringIO()
        env = dict(os.environ)
        env.pop(edit.IPC_HOOK, None)
        # 关掉 fzf：测试不该真拉起一个选择器（要测它的话自己打 use_fzf 的补丁）
        env[edit.EDIT_FZF] = self.fzf
        env.update(extra_env or {})

        if hook is not None:
            env[edit.IPC_HOOK] = hook

        with ExitStack() as stack:
            stack.enter_context(patch.object(sys, 'argv', ['edit.py', *argv]))
            stack.enter_context(patch.object(edit, 'PROC', self.proc))
            stack.enter_context(patch.dict(os.environ, env, clear=True))
            stack.enter_context(patch('builtins.input', return_value=answer))
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))

            try:
                edit.main()
                code: str | int | None = 0
            except SystemExit as e:
                code = e.code        # SystemExit.code 就是 str / int / None

        return out.getvalue(), err.getvalue(), code


class FindSocketsTest(ProcCase):
    """find_sockets：认 socket、推出安装目录与 CLI、按创建时间倒序"""

    def test_lists_windows(self):
        found = self.candidates()

        self.assertEqual([s['sock'] for s in found], [self.sock1, self.sock2])
        self.assertEqual([s['pid'] for s in found], ['101', '202'])
        self.assertEqual(found[0]['install'], self.install)
        self.assertEqual(found[0]['cli'], os.path.join(self.cli_dir, 'buddycn'))

    def test_ignores_other_sockets(self):
        """名字里没有 vscode-ipc- 的一律不认"""

        other = os.path.join(self.dir, 'other.sock')
        proc = make_proc(os.path.join(self.dir, 'alt'),
                         [(other, '303', self.install),
                          (self.sock1, '101', self.install)])

        with patch.object(edit, 'PROC', proc):
            found = edit.find_sockets()

        self.assertEqual([s['sock'] for s in found], [self.sock1])

    def test_no_proc(self):
        """没有 /proc（macOS）是 None，不是空列表：调用方靠它区分"不适用" """

        with patch.object(edit, 'PROC', os.path.join(self.dir, 'no-such')):
            self.assertIsNone(edit.find_sockets())

    def test_no_net_unix(self):
        """/proc 在但读不到 net/unix 也是 None"""

        empty = os.path.join(self.dir, 'empty-proc')
        os.makedirs(empty)

        with patch.object(edit, 'PROC', empty):
            self.assertIsNone(edit.find_sockets())

    def test_newest_first(self):
        """按创建时间倒序：新的排最前，跟路径名无关"""

        self.bind_at(self.sock1, 1_600_000_000)             # 2020-09
        self.bind_at(self.sock2, 1_700_000_000)             # 2023-11

        self.assertEqual([s['sock'] for s in self.candidates()],
                         [self.sock2, self.sock1])

    def test_same_created_keeps_path_order(self):
        """创建时间一样（同一个时钟 tick 里 bind）退回路径序：顺序仍然确定"""

        self.bind_at(self.sock1, 1_700_000_000)
        self.bind_at(self.sock2, 1_700_000_000)

        self.assertEqual([s['sock'] for s in self.candidates()],
                         [self.sock1, self.sock2])

    def test_unknown_created_sinks_but_is_kept(self):
        """读不到创建时间（文件不在了）的沉到最后，但不丢：--list 里显示 ?"""

        self.bind_at(self.sock1, 1_700_000_000)             # sock2 没有文件

        self.assertEqual([s['sock'] for s in self.candidates()],
                         [self.sock1, self.sock2])


class PruneTest(ProcCase):
    """--prune：只删没人 bind 的 vscode-ipc socket，活着的一个都不动

    安全第一：这些用例一律把 prune_dirs 锁死在临时目录里（patch 掉），真实的
    $XDG_RUNTIME_DIR 一个 socket 都不许碰 —— 唯一的"真删"路径也只扫临时目录。
    """

    def dead_sock(self, name):
        """造一个"死了的" socket 文件：bind 过、名字还在、没人再管它"""

        path = os.path.join(self.dir, name)
        s = socket.socket(socket.AF_UNIX)
        s.bind(path)
        s.close()                       # 名字留下（正是残留文件的样子）
        return path

    def prune(self, dry_run=False):
        """跑一次 prune_sockets：假 /proc + 只扫 self.dir"""

        with ExitStack() as stack:
            stack.enter_context(patch.object(edit, 'PROC', self.proc))
            stack.enter_context(patch.object(edit, 'prune_dirs', lambda: [self.dir]))
            return edit.prune_sockets(dry_run)

    def test_removes_dead_keeps_alive(self):
        """活着的（假 /proc 里 bind 着）不动；死掉的删掉；同名的普通文件不动"""

        alive = self.dead_sock('vscode-ipc-1.sock')     # sock1：make_proc 里 bind 着
        dead = self.dead_sock('vscode-ipc-dead.sock')   # 不在 net/unix 里
        plain = os.path.join(self.dir, 'vscode-ipc-plain.sock')

        with open(plain, 'w'):
            pass

        result = self.prune()

        self.assertEqual([p for _, p in result.removed], [dead])
        self.assertEqual((result.alive, result.not_socket, result.failed), (1, 1, []))
        self.assertFalse(os.path.exists(dead))
        self.assertTrue(os.path.exists(alive))
        self.assertTrue(os.path.exists(plain))

    def test_dry_run_removes_nothing(self):
        """--dry-run：照样列出会删哪些，但一个都不删"""

        dead = self.dead_sock('vscode-ipc-dead.sock')

        result = self.prune(dry_run=True)
        text = '\n'.join(edit.format_prune(result, True))

        self.assertEqual([p for _, p in result.removed], [dead])
        self.assertIn(dead, text)
        self.assertIn('（--dry-run：没有真删）', text)
        self.assertTrue(os.path.exists(dead))

    def test_sorted_oldest_first(self):
        """按 mtime 升序：最该删的（最旧）排最前"""

        young = self.dead_sock('vscode-ipc-young.sock')
        old = self.dead_sock('vscode-ipc-old.sock')

        os.utime(old, (1_600_000_000, 1_600_000_000))       # 2020-09
        os.utime(young, (1_700_000_000, 1_700_000_000))     # 2023-11

        result = self.prune(dry_run=True)

        self.assertEqual([p for _, p in result.removed], [old, young])
        self.assertTrue(edit.format_prune(result, True)[0].startswith('2020-'))

    def test_ignores_other_names(self):
        """名字不带 vscode-ipc- 或不以 .sock 结尾的，碰都不碰"""

        other = self.dead_sock('other.sock')
        prefixed = self.dead_sock('vscode-ipc-noext')

        result = self.prune()

        self.assertEqual(result.removed, [])
        self.assertTrue(os.path.exists(other))
        self.assertTrue(os.path.exists(prefixed))

    def test_prune_dirs(self):
        """候选目录：$XDG_RUNTIME_DIR / $TMPDIR / hook 所在目录 —— 去重，只留存在的"""

        env = {edit.IPC_HOOK: os.path.join(self.dir, 'hook.sock'),
               'XDG_RUNTIME_DIR': self.dir,
               'TMPDIR': os.path.join(self.dir, 'no-such')}

        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(edit.prune_dirs(), [self.dir])

        # 没有 XDG_RUNTIME_DIR 时靠 hook 所在目录兜底
        with patch.dict(os.environ, {edit.IPC_HOOK: os.path.join(self.dir, 'hook.sock')},
                        clear=True):
            self.assertEqual(edit.prune_dirs(), [self.dir])

    def test_no_proc(self):
        """没有 /proc：prune_sockets 返回 None，print_prune 报错退出（一个也不删）"""

        with patch.object(edit, 'PROC', os.path.join(self.dir, 'no-such')):
            self.assertIsNone(edit.prune_sockets())

            with self.assertRaises(SystemExit) as ctx:
                edit.print_prune()

        self.assertIn('没有', str(ctx.exception))

    def test_rejects_files_and_conflicts(self):
        """--prune 不接受文件参数，也不和 --init / --list / --interactive 一起用"""

        for argv in (('--prune', 'a.txt'), ('--prune', '--list'),
                     ('--prune', '--interactive'), ('--prune', '--init', 'fish')):
            with self.subTest(argv):
                _, _, code = self.run_main(*argv)

                self.assertTrue(str(code).startswith('edit --prune'), code)

    def test_main_dry_run(self):
        """走一遍 main：--prune --dry-run 打印清单，退出码 0，文件还在"""

        dead = self.dead_sock('vscode-ipc-dead.sock')

        with patch.object(edit, 'prune_dirs', lambda: [self.dir]):
            out, err, code = self.run_main('--prune', '--dry-run')

        self.assertEqual(code, 0)
        self.assertIn(dead, out)
        self.assertIn('（--dry-run：没有真删）', out)
        self.assertTrue(os.path.exists(dead))


class ProbeTest(ProcCase):
    """status 探测：真给假窗口发一次请求，把 workspace 填回候选"""

    def test_fills_workspace(self):
        self.add_window(path=self.sock1, body=status_body('/w/proj'))
        self.add_window(path=self.sock2, body=status_body('/w/other'))
        self.pin_created()                              # 断言按编号写，顺序得钉住

        socks = self.candidates()
        edit.probe_workspaces(socks)

        self.assertEqual([s['workspace'] for s in socks], ['/w/proj', '/w/other'])
        self.assertEqual(socks[0]['authority'], 'ssh-remote+7')

    def test_unreachable_is_none(self):
        """连不上或答非所问 -> workspace 留 None（显示成 ?），不抛异常"""

        self.add_window(path=self.sock1, body='{}')     # 不是 JSON 字符串

        socks = self.candidates()                        # sock2 没人监听
        edit.probe_workspaces(socks)

        self.assertIsNone(socks[0]['workspace'])
        self.assertIsNone(socks[1]['workspace'])

    def test_status_request_matches_cli(self):
        """探测用的 status 报文要和 CLI 的一模一样"""

        w = self.add_window(path=self.sock1, body=status_body('/w/proj'))

        edit.probe_workspaces(self.candidates())

        self.assertEqual(w.requests[-1], load_fixtures()['status']['msg'])


class ProtocolFixtureTest(unittest.TestCase):
    """拿真 CLI 的报文快照对照 open_request

    断言的是"字段集合 + 取值"，不是字节：CLI 用 chunked + keep-alive，我们用
    content-length + close，HTTP 头本来就不同（见 NOTES）。
    direct=false 那几条是现在交回 CLI 的，断言 open_request 翻不出来 —— 哪天
    直连支持了，这条会失败，正好提醒把 direct 改成 true。
    """

    def cases(self):
        data = load_fixtures()

        self.assertTrue(data, 'fixtures/protocol.json 是空的')

        return data

    def test_open_matches_cli(self):
        for name, case in sorted(self.cases().items()):
            if case['msg'].get('type') != 'open':
                continue                            # status 另有断言

            with self.subTest(name):
                # diff 记的是我们与 CLI 故意不同的字段，值取我们的
                want = dict(case['msg'], **case.get('diff', {}))
                # --wait 那条要带上 marker，否则按设计会翻不出来（交回 CLI）
                got = edit.open_request(case['args'],
                                        case['msg'].get('waitMarkerFilePath'))

                if not case['direct']:
                    self.assertIsNone(got, '%s 现在该交回 CLI' % name)
                    continue

                self.assertEqual(got, want)

    def test_open_external_matches_cli(self):
        """openExternal 那条（链接走的那条）：字段与取值都和 CLI 一致"""

        case = self.cases()['open-external']

        self.assertEqual(case['msg']['type'], 'openExternal')
        # args 是 ['--openExternal', <链接>…]：去掉选项就是 uris
        self.assertEqual(edit.open_external_msg(case['args'][1:]), case['msg'])

    def test_diff_is_still_needed(self):
        """标了 diff 的字段必须真的与 CLI 不同，否则上游改了、例外该删"""

        for name, case in sorted(self.cases().items()):
            for key, ours in (case.get('diff') or {}).items():
                with self.subTest(name + '.' + key):
                    self.assertNotEqual(
                        case['msg'].get(key), ours,
                        '%s.%s 已经和 CLI 一致了，例外该删掉' % (name, key))


class WaitTest(EditCase):
    """--wait / -w：直连发 marker，等窗口把它删掉（= 等文件被关）"""

    def test_marker_in_request(self):
        for flag in ('--wait', '-w'):
            with self.subTest(flag):
                msg = edit.open_request([flag, self.a], '/m')

                self.assertEqual(msg['waitMarkerFilePath'], '/m')
                self.assertEqual(msg['fileURIs'], ['file://' + self.a])

    def test_without_marker_falls_back(self):
        """没给 marker 就翻不出来 —— CLI 自己会造一个"""

        self.assertIsNone(edit.open_request(['--wait', self.a]))

    def test_only_folder_falls_back(self):
        """CLI 要求 --wait 至少带一个文件，只给目录它也不认"""

        self.assertIsNone(edit.open_request(['--wait', self.spaced], '/m'))

    def test_end_to_end(self):
        """假窗口收到就删 marker：edit 该等到了再退，且不回退 CLI"""

        self.win = self.add_window(unlink_marker=True)
        proc = self.run_edit('--wait', self.a, hook=self.win.path)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIsNone(self.cli_args(), '不该回退到 CLI')

        marker = self.win.requests[-1]['waitMarkerFilePath']
        self.assertTrue(os.path.basename(marker).startswith('edit-wait-'), marker)
        self.assertFalse(os.path.exists(marker), 'marker 该被删掉')

    def test_marker_cleaned_when_falls_back(self):
        """报文翻不出来时不能把 marker 留在 /tmp"""

        before = set(glob.glob(os.path.join(tempfile.gettempdir(), 'edit-wait-*')))

        self.win = self.add_window()
        proc = self.run_edit('--wait', '--bogus', self.a, hook=self.win.path)

        self.assertEqual(proc.returncode, 7, proc.stderr)   # 假 CLI 被调起
        # --bogus 不认识（整成 other）-> 翻不出来交回 CLI；--wait 被摘掉（假 CLI 不是
        # VS Code 系），我们造的 marker 已收回
        self.assertEqual(self.cli_args(), '--bogus ' + self.a)

        left = set(glob.glob(os.path.join(tempfile.gettempdir(), 'edit-wait-*'))) - before
        self.assertEqual(left, set(), 'marker 该被收回去')

    def test_wait_dropped_for_other_cli(self):
        """交回的 CLI 不是 VS Code 系（这里假 CLI 谁都不认）：--wait / -w 摘掉

        vim 没有 --wait（实测 Unknown option argument 退出 1），-w 在 vim 里还是
        "把键入的命令写进文件"，留着会坏事；而终端 vim 本来就前台阻塞到退出。
        """

        for flag in ('--wait', '-w'):
            with self.subTest(flag):
                proc = self.run_edit('--dry-run', flag, self.a)

                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.split(), [self.fake_cli, self.a])

    def test_wait_kept_for_code_cli(self):
        """VS Code 系认得 --wait：原样交给它（直连翻不出来时它会自己造 marker）"""

        self.assertEqual(edit.cli_argv(['--wait', self.a], edit.CLI_KIND_CODE),
                         ['--wait', self.a])

    def test_wait_marker_returns_when_deleted(self):
        marker = self._touch('marker')

        def remove() -> None:            # 别用 lambda + and：unlink 返回 None，读起来像有话要说
            if os.path.exists(marker):
                os.unlink(marker)

        threading.Timer(0.05, remove).start()
        edit.wait_marker(marker, interval=0.01)

        self.assertFalse(os.path.exists(marker))

    def test_wait_marker_removes_on_interrupt(self):
        """Ctrl-C：先把 marker 收回去，再把中断抛给 main（那边转成 130）"""

        marker = self._touch('marker')

        with patch('time.sleep', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                edit.wait_marker(marker)

        self.assertFalse(os.path.exists(marker))


class OpenExternalTest(ProcCase):
    """链接：normalize 认出来就归浏览器（openExternal 报文），不是 open 的 fileURIs

    多数用例走子进程（run_edit，EDIT_CLI 指向假 CLI）；"没有程序能开链接"那条
    要在进程内跑（run_main）—— 那之后就是 exec，测试进程不能真被换掉。
    """

    URL = 'https://fishshell.com/docs/4.9/cmds/abbr.html'

    def _script(self, name):
        """写一个把参数写进 $FAKE_CLI_OUT、再以 7 退出的脚本（假 CLI / 假浏览器）"""

        path = os.path.join(self.dir, name)

        with open(path, 'w') as f:
            f.write('#!/bin/sh\nprintf "%s" "$*" > "$FAKE_CLI_OUT"\nexit 7\n')

        os.chmod(path, 0o755)

        return path

    def code_cli(self):
        """假 CLI 改名 buddycn：cli_kind 判成 code 系（认 --openExternal）"""

        self.fake_cli = self._script('buddycn')

        return self.fake_cli

    def log_cli(self, name):
        """假 CLI：把**每次**调用追加进 $FAKE_CLI_LOG，退出 7

        与 _script 的区别是"追加"：那台 CLI 一次 edit 里可能被调两次（混给文件时先
        --openExternal、再接文件），写 $FAKE_CLI_OUT 会把上一次覆盖掉，就看不出顺序了。
        """

        path = os.path.join(self.dir, name)

        with open(path, 'w') as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$FAKE_CLI_LOG"\nexit 7\n')

        os.chmod(path, 0o755)

        return path

    def test_sent_to_window(self):
        msg = self.open_msg(self.URL)

        self.assertEqual(msg, {'type': 'openExternal', 'uris': [self.URL]})

    def test_many_uris(self):
        win = self.add_window()
        proc = self.run_edit(self.URL, 'https://example.com/x',
                             hook=win.path)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(win.requests), 1, '一次发完，别一条链接一个请求')
        self.assertEqual(win.requests[0]['uris'],
                         [self.URL, 'https://example.com/x'])

    def test_dry_run_prints_socket_json(self):
        self.win = self.add_window()
        proc = self.run_edit('--dry-run', self.URL, hook=self.win.path)

        self.assertEqual(proc.returncode, 0, proc.stderr)

        head, _, rest = proc.stdout.strip().partition(' ')
        self.assertEqual(head, 'socket')

        sock, _, payload = rest.partition(' ')
        self.assertEqual(sock, self.win.path)
        self.assertEqual(json.loads(payload),
                         {'type': 'openExternal', 'uris': [self.URL]})
        self.assertEqual(self.win.requests, [], '--dry-run 不该真发')

    def test_window_500_skips_code_cli_uses_browser(self):
        """窗口 500：跳过 code 系 CLI（同一个 socket，必然再 500，白起一次 node），
        直落系统浏览器 —— 那是另一个通道，不依赖窗口"""

        self.code_cli()
        browser = self._script('my-browser')
        win = self.add_window(code=500, body='boom')
        proc = self.run_edit(self.URL, hook=win.path,
                             extra_env={'BROWSER': browser})

        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertIn('窗口不认这条报文', proc.stderr)
        self.assertIn('改用系统浏览器', proc.stderr)
        self.assertEqual(self.cli_args(), self.URL)

    def test_window_gone_without_browser_exits(self):
        """窗口没了、BROWSER 与兜底都没有：退出并说清是窗口这条路不通"""

        self.code_cli()

        with patch.object(edit, 'OPENERS', ()):
            out, _, code = self.run_main(self.URL,
                                         extra_env={'BROWSER': ''},
                                         hook=self.add_window(silent=True).path)

        self.assertIn('没有 IDE 窗口', str(code))
        self.assertEqual(out, '')

    def test_falls_back_to_browser(self):
        """没有窗口、CLI 也不是 code 系（假 CLI 谁都不认）：走 $BROWSER"""

        browser = self._script('my-browser')
        proc = self.run_edit(self.URL, extra_env={'BROWSER': browser})

        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertEqual(self.cli_args(), self.URL, '链接原样追加在 BROWSER 后面')

    def test_stranded_remote_cli_skipped_to_browser(self):
        """EDIT_CLI 显式点名 remote-cli、但没有 hook：它必被拒，直接落系统浏览器"""

        # 拼一个 server 端结构：ide/bin/remote-cli/code + ide/bin/node
        # （have_remote_cli 看的就是 remote-cli/../../node）
        remote_dir = os.path.join(self.dir, 'ide', 'bin', 'remote-cli')
        os.makedirs(remote_dir, exist_ok=True)

        stranded_marker = os.path.join(self.dir, 'remote-ran.txt')
        code_exe = os.path.join(remote_dir, 'code')
        with open(code_exe, 'w') as f:
            f.write('#!/bin/sh\ntouch "$STRANDED_MARKER"\nexit 0\n')
        os.chmod(code_exe, 0o755)

        node_exe = os.path.join(self.dir, 'ide', 'bin', 'node')
        with open(node_exe, 'w') as f:
            f.write('#!/bin/sh\nexit 0\n')
        os.chmod(node_exe, 0o755)

        browser = os.path.join(self.dir, 'my-browser')
        browser_out = os.path.join(self.dir, 'browser-args.txt')
        with open(browser, 'w') as f:
            f.write('#!/bin/sh\nprintf "%s" "$*" > "$FAKE_BROWSER_OUT"'
                    '\nexit 0\n')
        os.chmod(browser, 0o755)

        if os.path.exists(stranded_marker):
            os.remove(stranded_marker)

        proc = self.run_edit(
            self.URL,
            extra_env={'EDIT_CLI': code_exe, 'BROWSER': browser,
                       'FAKE_BROWSER_OUT': browser_out,
                       'STRANDED_MARKER': stranded_marker})

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(os.path.exists(stranded_marker),
                         'remote-cli 没 hook，不该白跑')
        with open(browser_out) as f:
            self.assertEqual(f.read(), self.URL, '链接落系统浏览器')
        self.assertIn('remote-cli 只认', proc.stderr)
        self.assertIn('改用系统浏览器', proc.stderr)

    def test_browser_env_may_take_args(self):
        """$BROWSER 可以带参数（fish 的 help 就是这么调的）：切成 argv 再拼链接"""

        with patch.dict(os.environ, {'BROWSER': 'true -a'}):
            self.assertEqual(edit.find_browser(), [shutil.which('true'), '-a'])

    def test_browser_pointing_at_itself_is_skipped(self):
        """BROWSER 指向自身时跳过：没有窗口可直连会一圈圈 exec 回自己"""

        with patch.dict(os.environ, {'BROWSER': EDIT}):
            with patch.object(edit, 'OPENERS', ()):     # 断掉兜底，结果才是确定的
                self.assertIsNone(edit.find_browser())

    def test_browser_name_resolving_to_self_is_skipped(self):
        """BROWSER='edit' 解析到自身时也跳过（自建软链，不依赖 PATH 里那份是谁）"""
        bindir = os.path.join(self.dir, 'bin')
        os.mkdir(bindir)
        os.symlink(EDIT, os.path.join(bindir, 'edit'))
        env = {'BROWSER': 'edit',
               'PATH': bindir + os.pathsep + os.environ.get('PATH', '')}

        with patch.dict(os.environ, env):
            with patch.object(edit, 'OPENERS', ()):
                self.assertIsNone(edit.find_browser())

    def test_file_url_opens_local_file(self):
        """file:// 当本地文件（同 vim 的 file://$PWD/README.md），:行号照旧认"""

        self.assertEqual(edit.normalize(['file://' + self.a]), [('file', self.a)])
        self.assertEqual(edit.normalize(['file://' + self.b + ':3']),
                         [('goto', self.b, '3', None)])

        msg = self.open_msg('file://' + self.a)

        self.assertEqual(msg['type'], 'open')
        self.assertEqual(msg['fileURIs'], ['file://' + self.a])

    def test_file_url_with_host_is_rejected(self):
        """file:// 带了主机名就不是本地路径：报错说清，不猜成相对路径"""

        proc = self.run_edit('file://elsewhere/a.txt')

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn('只认本机路径', proc.stderr)
        self.assertIsNone(self.cli_args(), '不该交给 CLI')

    def test_file_and_url_both_done(self):
        """混着给：链接先走 openExternal，文件照常开（两个请求，各走各那条路）"""

        win = self.add_window()
        proc = self.run_edit(self.a, self.URL, hook=win.path)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([r['type'] for r in win.requests],
                         ['openExternal', 'open'])
        self.assertEqual(win.requests[0]['uris'], [self.URL])
        self.assertEqual(win.requests[1]['fileURIs'], ['file://' + self.a])

    def test_goto_and_url_both_done(self):
        """带行号文件 + 链接：也得两个请求（has_open_target 不能漏 goto）"""

        win = self.add_window()
        proc = self.run_edit(self.a + ':12', self.URL, hook=win.path)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([r['type'] for r in win.requests],
                         ['openExternal', 'open'])
        self.assertEqual(win.requests[0]['uris'], [self.URL])
        self.assertEqual(win.requests[1]['fileURIs'],
                         ['file://' + self.a + ':12'])
        self.assertTrue(win.requests[1]['gotoLineMode'])

    def test_wait_file_url_goto_not_misuse(self):
        """--wait + file://…:行号：带行号文件也是文件，两个检测器都不该误报"""

        target = 'file://' + self.b + ':3'
        self.assertEqual(
            edit.wait_but_no_file(edit.normalize(['--wait', target])),
            (False, None))

        # 端到端（无窗口，假 CLI 谁都不认）：行号被 goto 翻译摘掉，路径交给 CLI
        proc = self.run_edit('--wait', target)

        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertEqual(self.cli_args(), self.b)

    def test_file_and_url_no_window_does_both(self):
        """没窗口：浏览器后台开链接，main 继续把文件交给 CLI —— 文件不静默丢弃"""

        browser = os.path.join(self.dir, 'my-browser')
        browser_out = os.path.join(self.dir, 'browser-args.txt')

        # 浏览器记录写进单独的文件：它和假 CLI 同时跑，不能共用 FAKE_CLI_OUT
        with open(browser, 'w') as f:
            f.write('#!/bin/sh\nprintf "%s" "$*" > "$FAKE_BROWSER_OUT"'
                    '\nexit 0\n')

        os.chmod(browser, 0o755)

        proc = self.run_edit(self.a, self.URL,
                             extra_env={'BROWSER': browser,
                                        'FAKE_BROWSER_OUT': browser_out})

        self.assertEqual(proc.returncode, 7, proc.stderr)       # 假 CLI 以 7 退出
        self.assertEqual(self.cli_args(), self.a, '文件照旧交给 CLI')

        # 浏览器是后台 Popen：轮询它落下的记录（5s 足够）
        for _ in range(100):
            if os.path.exists(browser_out):
                break
            time.sleep(0.05)

        with open(browser_out) as f:
            self.assertEqual(f.read(), self.URL, '链接后台交给浏览器')

    def test_dry_run_no_window_lists_both_actions(self):
        """无窗口 --dry-run：链接与文件两行都列出（与真实执行不再有分叉）"""

        browser = self._script('my-browser')
        proc = self.run_edit('--dry-run', self.a, self.URL,
                             extra_env={'BROWSER': browser})

        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.strip().split('\n')
        self.assertEqual(len(lines), 2, proc.stdout)
        self.assertTrue(lines[0].endswith(self.URL), lines[0])
        self.assertTrue(lines[1].endswith(self.a), lines[1])

    def test_code_cli_and_file_no_window_both_done(self):
        """无窗口 + code 系 CLI + 混给文件：CLI 收 --openExternal、文件照旧交给它

        这一级只能起子进程（execv 会把进程换掉、文件那份就丢了）。是 fire-and-forget
        的 Popen，所以**不断言两次调用的先后** —— 那个保证已经没有了（见 open_uris
        的 keep_alive 一段）；要守的是"两次都发生了，且各自带对参数"。
        """

        # 追加写日志而不是像 _script 那样写 $FAKE_CLI_OUT：要看的正是"被调了两次"
        log = os.path.join(self.dir, 'cli-log')
        cli = self.log_cli('buddycn')

        proc = self.run_edit(self.a, self.URL,
                             extra_env={'EDIT_CLI': cli, 'FAKE_CLI_LOG': log})

        self.assertEqual(proc.returncode, 7, proc.stderr)   # 最后一手是 execv，退出码来自 CLI

        with open(log) as f:
            calls = f.read().splitlines()

        self.assertEqual(sorted(calls),
                         sorted(['--openExternal ' + self.URL, self.a]),
                         '两次调用都得在：一次带 --openExternal、一次带文件')

    def test_plain_file_is_not_a_url(self):
        """回归：不像链接的参数照旧当文件名，别被"隐式识别"顺手改掉"""

        msg = self.open_msg(self.a)

        self.assertEqual(msg['type'], 'open')
        self.assertEqual(msg['fileURIs'], ['file://' + self.a])

    def test_no_way_to_open(self):
        """没有窗口、CLI 不是 code 系、BROWSER 与兜底都没有：报错退出，不 exec"""

        with patch.object(edit, 'OPENERS', ()):
            out, _, code = self.run_main(self.URL,
                                         extra_env={'EDIT_CLI': '/bin/true',
                                                    'BROWSER': ''})

        self.assertIn('没有 IDE 窗口', str(code))
        self.assertEqual(out, '')


class ListTest(ProcCase):
    """--list：表格里要有 socket / cli / workspace，当前那个标 *"""

    def test_list(self):
        self.add_window(path=self.sock1, body=status_body('/w/proj'))

        out, err, code = self.run_main('--list')

        self.assertEqual(code, 0)
        self.assertEqual(err, '')

        rows = out.strip().split('\n')
        self.assertEqual(len(rows), 3)                  # 表头 + 两个窗口
        self.assertIn(self.sock1, rows[1])
        self.assertIn('buddycn', rows[1])
        self.assertIn('/w/proj', rows[1])
        self.assertIn('?', rows[2])                      # 没人监听的那个

    def test_marks_current(self):
        self.add_window(path=self.sock1, body=status_body('/w/proj'))

        out, _, _ = self.run_main('--list', hook=self.sock1)

        rows = out.strip().split('\n')
        self.assertTrue(rows[1].startswith('*'))
        self.assertFalse(rows[2].startswith('*'))

    def test_rejects_files(self):
        _, _, code = self.run_main('--list', self.a)

        self.assertIn('不接受文件参数', code)

    def test_shows_creation_time(self):
        """time 列 = socket 文件的创建（bind）时间，行序也按它倒序（新的在前）

        文件不在了的那行显示 ?，见 test_list（sock2 没人监听）。
        """

        self.bind_at(self.sock1, 1_600_000_000)             # 2020-09
        self.bind_at(self.sock2, 1_700_000_000)             # 2023-11

        out, _, _ = self.run_main('--list')

        rows = out.strip().split('\n')

        self.assertTrue(rows[1].startswith('   1  2023-'), rows[1])
        self.assertIn(self.sock2, rows[1])
        self.assertTrue(rows[2].startswith('   2  2020-'), rows[2])
        self.assertIn(self.sock1, rows[2])


class InteractiveOpenTest(ProcCase):
    """--interactive <文件>：挑中的窗口直接开文件（不必先 --init 导入 hook）"""

    def setUp(self):
        super().setUp()
        self.w1 = self.add_window(path=self.sock1, body=status_body('/w/proj'))
        self.w2 = self.add_window(path=self.sock2, body=status_body('/w/other'))
        self.pin_created()                              # 1 号 = sock1，断言才不飘

    def opens(self, win):
        """该窗口收到的 open 报文（探测 workspace 的 status 不算）"""

        return [m for m in win.requests if m.get('type') == 'open']

    def test_opens_in_chosen_window(self):
        _, _, code = self.run_main('--interactive', self.a, answer='2')

        self.assertEqual(code, 0)
        self.assertEqual(self.opens(self.w1), [], '1 号不该被打开')
        self.assertEqual(self.opens(self.w2)[-1]['fileURIs'], ['file://' + self.a])

    def test_dry_run_shows_chosen_socket(self):
        out, _, code = self.run_main('--dry-run', '--interactive', self.a, answer='2')

        self.assertEqual(code, 0)
        self.assertTrue(out.startswith('socket %s ' % self.sock2), out)
        self.assertEqual(self.opens(self.w1), [])
        self.assertEqual(self.opens(self.w2), [], '--dry-run 不该真发')

    def test_hook_is_written_back(self):
        """挑完把 socket 写回 VSCODE_IPC_HOOK_CLI：后面的 current_socket() 都是它"""

        seen = {}

        def spy(sock, msg, **kw):
            seen['sock'] = sock
            seen['hook'] = os.environ.get(edit.IPC_HOOK)

            return edit.Reply(True, '', '')

        with patch.object(edit, 'socket_reply', spy):
            _, _, code = self.run_main('--interactive', self.a, answer='2')

        self.assertEqual(code, 0)
        self.assertEqual(seen['sock'], self.sock2)
        self.assertEqual(seen['hook'], self.sock2)

    def test_enter_picks_current(self):
        """有 hook 时回车 = 当前窗口"""

        self.run_main('--interactive', self.a, hook=self.sock1, answer='')

        self.assertEqual(self.opens(self.w1)[-1]['fileURIs'], ['file://' + self.a])
        self.assertEqual(self.opens(self.w2), [])

    def test_cancel(self):
        _, _, code = self.run_main('--interactive', self.a, answer='q')

        self.assertIn('没有选中窗口', code)
        self.assertEqual(self.opens(self.w1), [])
        self.assertEqual(self.opens(self.w2), [])

    def test_conflicts_with_list(self):
        _, _, code = self.run_main('--interactive', '--list', self.a)

        self.assertIn('冲突', code)


class NoHookTest(ProcCase):
    """没有 hook 时的两条路：--first 取最新那个窗口；remote-cli 那条给能照做的提示"""

    def make_sock(self, path, when):
        """造一个真 socket 文件，并把它 mtime 设成 when（排序看它）"""

        s = socket.socket(socket.AF_UNIX)
        s.bind(path)
        s.close()
        os.utime(path, (when, when))

    def test_first_takes_newest(self):
        """--first：没 hook 也直连窗口，不用 stdin —— 取的是最新的那个（sock2）"""

        self.make_sock(self.sock1, 1_600_000_000)    # 2020-09
        self.make_sock(self.sock2, 1_700_000_000)    # 2023-11

        out, err, code = self.run_main('--first', '--dry-run', self.a)

        self.assertEqual(code, 0)
        self.assertTrue(out.startswith('socket ' + self.sock2 + ' '), out)

    def test_first_without_windows(self):
        """--first 但一个窗口都没有：报错退出，别悄悄回退去开 vim"""

        self.proc = make_proc(os.path.join(self.dir, 'alt'), [])    # run_main 会用它

        out, err, code = self.run_main('--first', '--dry-run', self.a)

        self.assertIn('没有可用的窗口', str(code))

    def test_hint_for_remote_cli_without_hook(self):
        """选中 remote-cli 又没 hook：换成能照做的提示（CLI 自己那句看不出该干什么）"""

        cli = os.path.join(self.dir, 'bin', 'remote-cli', 'buddycn')
        os.makedirs(os.path.dirname(cli))

        # have_remote_cli 认的结构：目录叫 remote-cli + 上两级的 node 可执行
        for path in (cli, os.path.join(self.dir, 'node')):
            with open(path, 'w'):
                pass
            os.chmod(path, 0o755)

        out, err, code = self.run_main('--dry-run', self.a, extra_env={edit.EDIT_CLI: cli})

        self.assertEqual(code, 0)
        self.assertIn(cli, out)                     # --dry-run 照旧打印要跑的命令
        self.assertIn('remote-cli 只认 IDE 集成终端', err)
        self.assertIn('edit --interactive', err)
        self.assertIn('2 个候选 socket', err)        # 假 /proc 里 sock1 / sock2

    def test_no_hint_for_plain_cli(self):
        """交回 vim / $EDITOR 那条路一个字都不多打（git commit 的 stderr 不能被污染）"""

        out, err, code = self.run_main('--dry-run', self.a,
                                       extra_env={edit.EDIT_CLI: self.fake_cli})

        self.assertEqual(code, 0)
        self.assertNotIn('remote-cli', err)
        self.assertNotIn('--interactive', err)


class FzfTest(ProcCase):
    """--interactive 有 fzf 时用它挑窗口（这里把 fzf 换成假的 subprocess.run）"""

    def setUp(self):
        super().setUp()
        self.w1 = self.add_window(path=self.sock1, body=status_body('/w/proj'))
        self.w2 = self.add_window(path=self.sock2, body=status_body('/w/other'))
        self.pin_created()                              # 行序 = 编号 = 1 号 sock1

    def opens(self, win):
        return [m for m in win.requests if m.get('type') == 'open']

    def run_fzf(self, out, code=0, answer='1'):
        """假 fzf 返回 out（code=130 = Esc / Ctrl-C 取消，别的非 0 = fzf 出错）"""

        seen = {}

        def fake(argv, **kw):
            seen['argv'] = argv
            seen['input'] = kw.get('input')

            return subprocess.CompletedProcess(argv, code, out, '')

        with patch.object(edit, 'use_fzf', lambda: True), \
                patch('subprocess.run', fake):
            self.out, self.err, self.code = self.run_main('--interactive', self.a,
                                                          answer=answer)

        return seen

    def test_selects_line(self):
        """选中 2 号那行 -> 开在 2 号窗口（行首编号反查候选项）"""

        lines = edit.format_sockets(self.candidates(), None)
        seen = self.run_fzf(lines[2] + '\n')

        self.assertEqual(seen['argv'][0], 'fzf')
        self.assertIn('--header-lines=1', seen['argv'])
        self.assertIn(self.sock1, seen['input'])
        self.assertEqual(self.opens(self.w1), [], '1 号不该被打开')
        self.assertEqual(self.opens(self.w2)[-1]['fileURIs'], ['file://' + self.a])

    def test_cancel_exits(self):
        """Esc / Ctrl-C（fzf 退出码 130）就是取消：直接退出，不再问一遍"""

        self.run_fzf('', code=130, answer='1')

        self.assertIn('没有选中窗口', self.code)            # 和编号输入按 q 同一句收场
        self.assertNotIn('选择窗口编号', self.err)          # 没落回编号输入
        self.assertEqual(self.opens(self.w1), [])
        self.assertEqual(self.opens(self.w2), [])

    def test_spawn_failure_falls_back(self):
        """fzf 拉不起来（OSError）-> 仍落回编号输入，行为和不装 fzf 时一致"""

        def boom(argv, **kw):
            raise FileNotFoundError(2, 'No such file or directory', 'fzf')

        with patch.object(edit, 'use_fzf', lambda: True), \
                patch('subprocess.run', boom):
            self.out, self.err, self.code = self.run_main('--interactive', self.a,
                                                          answer='1')

        self.assertEqual(self.code, 0)
        self.assertIn('选择窗口编号', self.err)
        self.assertEqual(self.opens(self.w1)[-1]['fileURIs'], ['file://' + self.a])
        self.assertEqual(self.opens(self.w2), [])

    def test_error_falls_back(self):
        """fzf 自己报错（非 0，也不是 130）-> 同样落回编号输入"""

        self.run_fzf('', code=2, answer='2')

        self.assertIn('选择窗口编号', self.err)
        self.assertEqual(self.opens(self.w1), [])
        self.assertEqual(self.opens(self.w2)[-1]['fileURIs'], ['file://' + self.a])

    def test_unparsable_line_falls_back(self):
        """选中的行认不出编号 -> 同样落到编号输入"""

        self.run_fzf('garbage\n', code=0, answer='1')

        self.assertIn('选择窗口编号', self.err)
        self.assertEqual(self.opens(self.w1)[-1]['fileURIs'], ['file://' + self.a])

    def test_stdout_stays_clean(self):
        """fzf 的界面走 stderr：stdout 仍只留给 --init 的片段"""

        self.run_fzf(edit.format_sockets(self.candidates(), None)[2] + '\n')

        self.assertEqual(self.out, '')

    def test_not_used_when_off(self):
        """EDIT_FZF=0：根本不拉 fzf"""

        def boom(*a, **kw):
            raise AssertionError('不该拉起 fzf')

        with patch('subprocess.run', boom):
            self.out, self.err, self.code = self.run_main('--interactive', self.a,
                                                          answer='2')

        self.assertEqual(self.opens(self.w1), [])
        self.assertEqual(self.opens(self.w2)[-1]['fileURIs'], ['file://' + self.a])


class UseFzfTest(unittest.TestCase):
    """use_fzf：显式关掉 / stdin 不是 tty / 没装 fzf 都不用"""

    def env(self, **over):
        env = {k: v for k, v in os.environ.items() if k != edit.EDIT_FZF}
        env.update(over)

        return env

    def patched(self, env, isatty, has_fzf):
        stdin = patch('sys.stdin')
        which = patch.object(edit.shutil, 'which', lambda n: '/bin/fzf' if has_fzf else None)

        return patch.dict(os.environ, env, clear=True), stdin, which

    def check(self, env, isatty, has_fzf, want):
        envp, stdin, which = self.patched(env, isatty, has_fzf)

        with envp, stdin as s, which:
            s.isatty.return_value = isatty

            self.assertEqual(edit.use_fzf(), want)

    def test_off_values(self):
        """ENV_OFF 那一套（大小写不敏感）都算关 —— 和 EDIT_DEBUG 共用同一个判据"""

        for off in edit.ENV_OFF + ('OFF', 'Never', 'FALSE', 'No'):
            with self.subTest(off):
                self.check(self.env(**{edit.EDIT_FZF: off}), True, True, False)

    def test_explicit_on(self):
        """显式设成"开"的值照样用 fzf（不是只看"设没设"）"""

        for on in ('1', 'yes', 'always'):
            with self.subTest(on):
                self.check(self.env(**{edit.EDIT_FZF: on}), True, True, True)

    def test_needs_tty(self):
        self.check(self.env(), False, True, False)

    def test_needs_fzf(self):
        self.check(self.env(), True, False, False)

    def test_on(self):
        self.check(self.env(), True, True, True)


class EnvFlagTest(unittest.TestCase):
    """env_flag：ENV_OFF 黑名单 + 必填的 default（两个开关默认值相反，写在调用点才清楚）"""

    def flag(self, value, default):
        """在"EDIT_DEBUG = value"（None = 没设）的环境下取 env_flag"""

        env = {} if value is None else {edit.EDIT_DEBUG: value}

        with patch.dict(os.environ, env, clear=True):
            return edit.env_flag(edit.EDIT_DEBUG, default)

    def test_unset_is_the_default(self):
        """没设 = default：靠它区分"默认关"（EDIT_DEBUG）与"默认开"（EDIT_FZF）

        老实现对"没设"也返回 False，于是 EDIT_FZF 只能在 use_fzf 里先判
        `EDIT_FZF in os.environ` 绕一下 —— 现在不用了。
        """

        self.assertFalse(self.flag(None, False))
        self.assertTrue(self.flag(None, True))

    def test_off_values(self):
        """ENV_OFF 那套都算关，哪怕 default 是"开" """

        for off in edit.ENV_OFF + ('OFF', 'Never', 'FALSE', 'No'):
            with self.subTest(off):
                self.assertFalse(self.flag(off, True))

    def test_anything_else_is_on(self):
        """黑名单：不在表里的非空值都算开 —— 拼错落在"开"（看得见）而不是"关"

        'f' 也在里面：ENV_OFF 已按 CMake 的 false 常量收窄（那边只有 FALSE，没有 F），
        所以 `EDIT_FZZ=f` 现在是开。
        """

        for on in ('1', 'yes', 'on', 'maybe', 'f'):
            with self.subTest(on):
                self.assertTrue(self.flag(on, False))

    def test_debug_defaults_to_off(self):
        """EDIT_DEBUG 没设 = 关：--debug 的默认值就是它（和 EDIT_FZF 相反）"""

        with patch.dict(os.environ, {}, clear=True), \
                patch.object(sys, 'argv', ['edit.py']):
            self.assertFalse(edit.build_args()[0].debug)


class InitTest(ProcCase):
    """--init：挑窗口 -> 只把该窗口的 hook 与 remote-cli 目录写进片段"""

    def test_interactive_picks_window(self):
        self.add_window(path=self.sock1, body=status_body('/w/proj'))
        self.add_window(path=self.sock2, body=status_body('/w/other'))
        self.pin_created()                              # 2 号 = sock2，断言才不飘

        out, err, code = self.run_main('--init', 'bash', '--interactive', answer='2')

        self.assertEqual(code, 0)
        self.assertIn('export %s=%s' % (edit.IPC_HOOK, self.sock2), out)
        self.assertIn(self.cli_dir, out)
        self.assertNotIn(self.sock1, out)               # 挑的是 2 号
        self.assertIn('选择窗口编号', err)               # 提示走 stderr

    def test_interactive_cancel(self):
        self.add_window(path=self.sock1, body=status_body('/w/proj'))

        out, _, code = self.run_main('--init', 'fish', '--interactive', answer='q')

        self.assertIn('没有选中窗口', code)
        self.assertEqual(out, '')                       # 取消了就什么都不输出

    def test_needs_hook(self):
        """不带 --interactive 且当前终端没 hook：报错，不给片段"""

        out, _, code = self.run_main('--init', 'bash')

        self.assertIn('当前终端没有', code)
        self.assertEqual(out, '')

    def test_interactive_needs_files(self):
        """不带 --init 又不给文件：挑了窗口也没东西可开"""

        _, _, code = self.run_main('--interactive')

        self.assertIn('要带文件', code)


class FakeStream:
    """假流：StringIO.isatty() 恒 False，auto 那几条判据要一个能指定是不是终端的"""

    def __init__(self, tty=True):
        self.tty = tty

    def isatty(self):
        return self.tty


class ColorTest(ProcCase):
    """--color / EDIT_COLOR：三态取值、auto 的判据、以及"只给结构性那几处上色"

    配色与判据移植自 fixcomm-py c3ebf44（那边对齐 logback 的 LOG_CONSOLE_PATTERN）。
    """

    def wants(self, mode, tty=True, env=None):
        """问"这条流上不上色"，TERM / NO_COLOR 由 env 给（默认给一个像样的 TERM）"""

        e = {'TERM': 'xterm'}
        e.update(env or {})

        with patch.dict(os.environ, e, clear=True):
            return edit.should_color(mode, FakeStream(tty))

    def test_always_and_never_ignore_terminal(self):
        """always / never 不看终端：强制就是强制"""

        self.assertTrue(self.wants('always', tty=False))
        self.assertFalse(self.wants('never', tty=True))

    def test_auto_needs_tty(self):
        """只有 auto 才看这条流是不是终端"""

        self.assertTrue(self.wants('auto', tty=True))
        self.assertFalse(self.wants('auto', tty=False))

    def test_dumb_term(self):
        """TERM=dumb：终端自称不支持，不上色"""

        self.assertFalse(self.wants('auto', env={'TERM': 'dumb'}))

    def test_no_term_counts_as_dumb(self):
        """TERM 整个没设：按 dumb 处理，不猜它能上色"""

        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(edit.should_color('auto', FakeStream(True)))

    def test_no_color(self):
        """NO_COLOR：按规范"设了且非空"才算，空串不算"""

        self.assertFalse(self.wants('auto', env={'NO_COLOR': '1'}))
        self.assertTrue(self.wants('auto', env={'NO_COLOR': ''}))

    def test_force_color(self):
        """FORCE_COLOR：非空且不是 0/false 就上色，压过 isatty / TERM / NO_COLOR"""

        self.assertTrue(self.wants('auto', tty=False, env={'FORCE_COLOR': '1'}))
        self.assertTrue(self.wants('auto', env={'FORCE_COLOR': '1', 'NO_COLOR': '1'}))
        self.assertTrue(self.wants('auto', env={'FORCE_COLOR': '1', 'TERM': 'dumb'}))

    def test_force_color_zero_only_means_no_force(self):
        """FORCE_COLOR=0 / false 只是"不强制"（等同没设），不是"强制关闭" """

        self.assertFalse(self.wants('auto', tty=False, env={'FORCE_COLOR': '0'}))
        self.assertTrue(self.wants('auto', tty=True, env={'FORCE_COLOR': 'false'}))

    def test_explicit_beats_force_color(self):
        """--color=never 仍是最大的：压过 FORCE_COLOR"""

        self.assertFalse(self.wants('never', env={'FORCE_COLOR': '1'}))

    def test_env_color(self):
        """EDIT_COLOR 认三个取值（大小写不敏感），认不出的回落 auto"""

        for want, val in (('never', 'NEVER'), ('always', 'always'), ('auto', 'AUTO')):
            with self.subTest(val), patch.dict(os.environ, {edit.EDIT_COLOR: val}):
                self.assertEqual(edit.env_color(), want)

        for bad in ('', '1', 'yes', 'colour'):
            with self.subTest(bad), patch.dict(os.environ, {edit.EDIT_COLOR: bad}):
                self.assertEqual(edit.env_color(), 'auto')

    def test_env_color_is_the_default(self):
        """EDIT_COLOR 就是 --color 的默认值：edit 常被当 $EDITOR 调起，命令行不在手里"""

        with patch.dict(os.environ, {edit.EDIT_COLOR: 'never'}), \
                patch.object(sys, 'argv', ['edit.py']):
            flags, _ = edit.build_args()

        self.assertEqual(flags.color, 'never')

    def test_bare_flag_means_always(self):
        """裸 --color = always：默认值与"省略取值"必须成对，否则裸用等于没传"""

        with patch.dict(os.environ, {}, clear=True), \
                patch.object(sys, 'argv', ['edit.py', '--color']):
            flags, _ = edit.build_args()

        self.assertEqual(flags.color, 'always')

    def test_value_then_file(self):
        """--color=always 后面照常跟文件"""

        with patch.dict(os.environ, {}, clear=True), \
                patch.object(sys, 'argv', ['edit.py', '--color=always', 'a.py']):
            flags, args = edit.build_args()

        self.assertEqual((flags.color, args), ('always', ['a.py']))

    def test_bare_flag_eats_the_filename(self):
        """已知代价：裸 --color 后直接跟文件 -> 文件名被当取值，argparse 用法错误退出

        留 nargs='?' 是为了"裸用 = always"那份便利，代价落在这一条上：报错是响的
        （exit 2），不会悄悄把文件当成别的东西。所以用法里写 --color=always <文件>。
        """

        with patch.dict(os.environ, {}, clear=True), \
                patch.object(sys, 'argv', ['edit.py', '--color', 'a.py']), \
                redirect_stderr(StringIO()):        # argparse 的用法提示，别混进测试输出
            with self.assertRaises(SystemExit):
                edit.build_args()

    def test_formats_use_levelmark(self):
        """两个格式串都用 %(levelmark)s：不上色也挂着 filter，格式化才不会缺字段"""

        self.assertIn('%(levelMark)s', edit.LOG_FORMAT)
        self.assertIn('%(levelMark)s', edit.LOG_FORMAT_COLOR)

        rec = logging.LogRecord('c', logging.WARNING, 'f', 1, 'boom', None, None)

        self.assertTrue(edit.LevelMark(False).filter(rec))     # 不过滤：照常往下走
        self.assertIn('<W> boom', logging.Formatter(edit.LOG_FORMAT).format(rec))

    def test_marks_current_and_header(self):
        """上色只落在两处：表头压暗、当前窗口那颗 * 亮黄；其余原样"""

        self.add_window(path=self.sock1, body=status_body('/w/proj'))
        self.pin_created()
        socks = self.candidates()
        rows = edit.format_sockets(socks, self.sock1, True)

        self.assertTrue(rows[0].startswith(edit.GRAY), rows[0])
        self.assertTrue(rows[1].startswith(edit.YELLOW + '*'), rows[1])
        self.assertNotIn('\x1b', rows[2])                # 不是当前窗口的那行不动
        self.assertIn(socks[0]['sock'], rows[1])         # 上色不改变内容

    def test_list_defaults_to_plain(self):
        """默认不上色：--list 的 stdout 不是终端时（--list > f）不该写进转义"""

        self.add_window(path=self.sock1, body=status_body('/w/proj'))

        out, _, _ = self.run_main('--list', hook=self.sock1)

        self.assertNotIn('\x1b', out)
        self.assertTrue(out.split('\n')[1].startswith('*'))

    def test_list_forced(self):
        """--color=always：不看终端，强制上色（edit --list --color=always | less -R）"""

        self.add_window(path=self.sock1, body=status_body('/w/proj'))

        out, _, _ = self.run_main('--list', '--color=always', hook=self.sock1)

        self.assertIn(edit.YELLOW + '*', out)

    def test_list_forced_by_env(self):
        """FORCE_COLOR=1：命令行没写 --color 也上色（edit 被当 $EDITOR 调起时用）"""

        self.add_window(path=self.sock1, body=status_body('/w/proj'))

        out, _, _ = self.run_main('--list', hook=self.sock1,
                                  extra_env={'FORCE_COLOR': '1'})

        self.assertIn(edit.YELLOW + '*', out)

    def test_prompt_list_is_colored(self):
        """fzf 关掉时走编号输入：那份列表写 stderr，按 stderr 自己的判据上色"""

        self.add_window(path=self.sock1, body=status_body('/w/proj'))

        _, err, _ = self.run_main('--interactive', '--color=always', self.a,
                                  hook=self.sock1, answer='1')

        self.assertIn(edit.YELLOW + '*', err)

    def test_fzf_gets_plain_lines(self):
        """喂给 fzf 的行不带转义：fzf 没加 --ansi，转义会被当字符画出来"""

        self.add_window(path=self.sock1, body=status_body('/w/proj'))
        self.pin_created()
        seen: dict[str, str] = {}

        def fake(argv, **kw):
            seen['input'] = kw.get('input', '')

            return subprocess.CompletedProcess(argv, 0, '1\n', '')

        with patch.object(edit, 'use_fzf', lambda: True), \
                patch('subprocess.run', fake):
            self.run_main('--interactive', '--color=always', self.a, hook=self.sock1,
                          answer='1')

        self.assertIn(self.sock1, seen['input'])
        self.assertNotIn('\x1b', seen['input'])


if __name__ == '__main__':
    unittest.main()
