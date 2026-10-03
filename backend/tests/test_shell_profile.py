import json
import os
import subprocess
import sys
import unittest
from dataclasses import replace
from unittest.mock import patch

from backend.core.shell_profile import ShellProfileResolver, render_command_tool_guidance


class ShellProfileTests(unittest.TestCase):
    def test_windows_profile_guidance_declares_syntax_without_internal_paths_or_examples(self):
        with patch("backend.core.shell_profile.shutil.which", return_value=os.path.abspath("pwsh.exe")):
            profile = ShellProfileResolver(platform="windows", shell="pwsh").resolve()

        self.assertEqual(profile.platform, "windows")
        self.assertEqual(profile.id, "pwsh")
        self.assertEqual(profile.highlighter_language, "powershell")

        guidance = render_command_tool_guidance(profile)
        self.assertIn("PowerShell 7.6", guidance)
        self.assertIn("windows", guidance)
        self.assertNotIn(profile.executable, guidance)
        self.assertEqual(guidance, render_command_tool_guidance(replace(profile, executable="Z:/internal/pwsh.exe")))
        for text in ("examples", "Get-ChildItem", "npm test", "print('hello')"):
            self.assertNotIn(text, guidance)

    @unittest.skipUnless(os.name == "nt", "requires Windows PowerShell")
    def test_windows_command_contract(self):
        profile = ShellProfileResolver(platform="windows").resolve()
        for command, stdout, returncode in (
            ("param([string]$Name = 'ok')\nWrite-Output $Name", "ok", 0),
            ("using namespace System.Text\nWrite-Output ([Encoding]::UTF8.WebName)", "utf-8", 0),
            ("#requires -Version 7.6\nWrite-Output 'requires-ok'", "requires-ok", 0),
            ("Write-Output 'before-exit'\nexit 7", "before-exit", 7),
            ("cmd.exe /d /c exit 3", "", 1),
        ):
            result = subprocess.run(
                profile.command_argv(command),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(result.returncode, returncode)
            self.assertEqual(result.stdout.strip(), stdout)
            self.assertEqual(result.stderr, "")

        text = "ASCII — 中文 😀"
        command = f"@'\n{text}\n'@ | & \"{sys.executable}\" -c \"import sys;print(sys.stdin.buffer.read().hex())\""

        result = subprocess.run(
            profile.command_argv(command),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        piped = bytes.fromhex(result.stdout.strip())
        self.assertEqual(piped.rstrip(b"\r\n"), text.encode("utf-8"))
        self.assertFalse(piped.startswith(b"\xef\xbb\xbf"))

        command = (
            "$OutputEncoding = [System.Text.Encoding]::GetEncoding(936); "
            f"@'\n中文\n'@ | & \"{sys.executable}\" -c \"import sys;print(sys.stdin.buffer.read().hex())\""
        )
        result = subprocess.run(
            profile.command_argv(command),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        gbk_piped = bytes.fromhex(result.stdout.strip())
        self.assertEqual(gbk_piped.rstrip(b"\r\n"), "中文".encode("gbk"))

    def test_windows_missing_pwsh_does_not_fall_back(self):
        with patch("backend.core.shell_profile.shutil.which", return_value=None) as which:
            with self.assertRaisesRegex(FileNotFoundError, "PowerShell 7.6"):
                ShellProfileResolver(platform="windows").resolve()
        which.assert_called_once_with("pwsh")

    def test_windows_rejects_other_interpreters(self):
        for shell in ("powershell", "cmd", "bash"):
            with self.subTest(shell=shell):
                with self.assertRaisesRegex(ValueError, "PowerShell 7"):
                    ShellProfileResolver(platform="windows", shell=shell).resolve()

    @unittest.skipUnless(os.name == "nt", "requires Windows PowerShell 7")
    def test_native_quotes_and_empty_arguments_are_preserved(self):
        profile = ShellProfileResolver(platform="windows").resolve()
        command = (
            f"& '{sys.executable}' -c 'import json,sys;print(json.dumps(sys.argv[1:]))' "
            "'a\"b' 'c''d' '$literal' '' 'C:\\中文\\尾\\' '{\"key\":\"value\"}'"
        )
        result = subprocess.run(profile.command_argv(command), check=True, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(json.loads(result.stdout), ['a"b', "c'd", "$literal", "", "C:\\中文\\尾\\", '{"key":"value"}'])
        result = subprocess.run(
            profile.command_argv(f"& '{sys.executable}' -c 'print(\"OK\")'"),
            check=True, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.stdout.strip(), "OK")

    @unittest.skipUnless(os.name == "nt", "requires Windows PowerShell 7")
    def test_resolved_interpreter_does_not_depend_on_command_path(self):
        profile = ShellProfileResolver(platform="windows").resolve()
        result = subprocess.run(
            profile.command_argv("Write-Output 'absolute-path-ok'"),
            env={**os.environ, "PATH": ""}, check=True, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.stdout.strip(), "absolute-path-ok")

    def test_posix_profiles_use_host_paths_and_shell_syntax_without_examples(self):
        for platform in ("linux", "darwin"):
            for shell in ("bash", "zsh", "sh"):
                with self.subTest(platform=platform, shell=shell):
                    profile = ShellProfileResolver(platform=platform, shell=shell).resolve()
                    self.assertEqual(profile.platform, platform)
                    self.assertEqual(profile.id, shell)
                    self.assertEqual(profile.path_separator, "/")
                    self.assertEqual(profile.line_ending, "\n")
                    guidance = render_command_tool_guidance(profile)
                    self.assertIn(profile.display_name, guidance)
                    self.assertIn("macOS" if platform == "darwin" else platform, guidance)
                    self.assertNotIn("darwin", guidance)
                    self.assertNotIn("PowerShell", guidance)
                    self.assertNotIn("Path separator", guidance)
                    self.assertNotIn("executable", guidance)
                    self.assertNotIn("examples", guidance)
                    self.assertNotIn("ls -la", guidance)
                    self.assertNotIn("Get-ChildItem", guidance)

    def test_posix_rejects_powershell(self):
        for platform in ("linux", "darwin"):
            with self.subTest(platform=platform):
                with self.assertRaisesRegex(ValueError, "Bash、Zsh"):
                    ShellProfileResolver(platform=platform, shell="pwsh").resolve()

    def test_auto_profile_resolves_current_platform(self):
        profile = ShellProfileResolver().resolve()

        if os.name == "nt":
            self.assertEqual(profile.platform, "windows")
            self.assertEqual(profile.id, "pwsh")
            self.assertTrue(os.path.isabs(profile.executable))
            self.assertEqual(profile.path_separator, "\\")
        else:
            self.assertIn(profile.platform, {"linux", "darwin"})
            self.assertIn(profile.id, {"bash", "zsh", "sh"})
            self.assertEqual(profile.path_separator, "/")


if __name__ == "__main__":
    unittest.main()
