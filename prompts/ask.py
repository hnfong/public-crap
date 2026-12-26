#!/usr/bin/env python3
# Executable from any CWD: it re-execs itself via
# `uv run --project <this dir> --no-sync python ask.py` (see below and
# pyproject.toml) so it picks up this directory's .venv (jinja2).

"""
This is a script to interact with llama.cpp models. It is a wrapper around the
llama.cpp binary that allows you to easily infer prompts and get responses. It
also allows you to use presets to make it easier to use.

Usage:

ask.py [OPTIONS] [PROMPT]

Options:

-h: Show this help message
-k: Keep the temporary prompt file
-D: Dry run

-P args:           Pass through arguments to llama.cpp
-C context:        Set the context for the prompt (not very useful)
-c size:           Set context size prompt (default: model default)
-d size:           Dynamic context size = prompt tokens+size (max is specified by -c)
-t temperature:    Set the temperature (default: 0.3)
-f file:           Input prompt file (can be a glob)
-o file:           Output file (can contain {n}, {m}, {f} for round, model, and file)
-p preset:         Set the preset to use (default: explain_this), can also be a question or instruction for CustomPreset
-m model:          Set the model to use. This can be a string in which case the first substring match in ~/Downloads or MODELS_PATH will be used.
-n rounds:         Set the number of rounds to run (default: 1)
-x ignore_prefix:  Set the prefix to ignore in the prompt file (default: #!)
-X extra_prompt:   Set the extra prompt to add to the assistant output (default: "")
-T template:       Set the template to use (default: chatml, but we hardcode some models to use different templates)
-Z n:              Stop after processing n files for each model

"""

import datetime
import getopt
import glob
import io
import re
import os
import shutil
import subprocess
import sys
import tempfile

# Re-exec under this project's .venv via uv, so ask.py works as an
# executable from any CWD: `uv run --project` locates the .venv next to
# this file (see pyproject.toml) instead of walking up from the CWD.
# --no-sync keeps this cheap; run `uv sync` in this directory once to
# create/update the venv. Guarded by an env var to avoid looping.
if not os.environ.get("ASK_UV_REEXEC"):
    _script = os.path.realpath(__file__)
    _uv = shutil.which("uv")
    if _uv:
        # Preserve how it was invoked (ask vs explain): argv[0] becomes
        # the real ask.py path after the re-exec.
        os.environ.setdefault("ASK_INVOKED_AS", os.path.basename(sys.argv[0]))
        os.environ["ASK_UV_REEXEC"] = "1"
        os.execve(_uv, [_uv, "run", "--project", os.path.dirname(_script),
                        "--no-sync", "python", _script, *sys.argv[1:]], os.environ)

LLAMA_CPP_PATH = os.environ.get("LLAMA_CPP_PATH") or shutil.which('llama-completion') or os.path.expanduser("~/projects/llama.gguf/llama-completion")
MODELS_PATH = os.environ.get("MODELS_PATH") or os.path.expanduser("~/Downloads/")

def model_glob(abbr):
    return glob.glob(f"{MODELS_PATH}/*{abbr}*.gguf") or glob.glob(f"{MODELS_PATH}/test_models/split_ggufs/*{abbr}*.gguf") 

DEFAULT_MODEL = "Qwen3.8-27B"
DEFAULT_CODE_INSTRUCT_MODEL = "Qwen3.8-27B"
DEFAULT_CODE_GENERATION_MODEL = "sweep-next-edit-v2" # FIM

# Presets

class Preset:
    def __init__(self, user_prompt):
        self.user_prompt = user_prompt
        self._system_message = ""

    def prompt(self):
        raise NotImplementedError("Please implement this method in a subclass", self.__class__)

    def system_message(self):
        assert self._system_message is not None
        return self._system_message

    def set_system_message(self, message):
        assert message is not None
        self._system_message = message


    def templated_prompt(self):
        # Implemented by mixins if needed
        return self.prompt()

    def has_postprocess(self):
        return False

    def override_model(self):
        return None

    def set_model(self, m):
        pass

    def get_model_info(self):
        return None

class EmptyPreset(Preset):
    def __init__(self, user_prompt, context):
        super().__init__(user_prompt)
        self.context = context
    def prompt(self):
        return self.user_prompt
    name = "empty"

class DefaultPreset(Preset):
    def __init__(self, user_prompt, context):
        super().__init__(user_prompt)
        self.context = context
        self._system_message = "You are a helpful, thoughtful and creative AI assistant. Give concise answers unless the answer would be better with more detail."

    name = "default"
    def prompt(self):
        return self.user_prompt

class CliPreset(Preset):
    def __init__(self, user_prompt, context):
        super().__init__(user_prompt)
        self.context = context
        self._system_message = "You are a helpful AI assistant."

    name = "cli"

    def get_os(self):
        import platform
        override = {'Darwin': 'macOS'}
        ret = platform.system()
        return override.get(ret) or ret

    def prompt(self):
        return f"[Only give the command. Do not explain unless necessary, but if you explain, put it in the form of comments appropriate for the script/language you are using as output. IMPORTANT: Make sure the output is executable.]\n[Environment: {os.environ.get('SHELL')}; Operating System: {self.get_os()}\n\n{self.user_prompt}\n"

# Note: this is not a preset, but a base class for dynamically generating a new
# base class with the string passed through the -p argument
class CustomPresetBase(Preset):
    def __init__(self, user_prompt, custom_prompt):
        self.custom_prompt = custom_prompt
        self._system_message = "You are a helpful assistant."
        self.user_prompt = user_prompt

    name = "custom_preset"

    def prompt(self):
        return f"# Instructions: {self.custom_prompt}\n---\n{self.user_prompt}\n---\n# Instructions: {self.custom_prompt}\n"

class AskUserPreset(Preset):
    def __init__(self, user_prompt, context):
        super().__init__(user_prompt)
        self._system_message = "You are a helpful, thoughtful and creative AI assistant."
        self._user_question = None
        self._override_model = None
    name = "ask_user"

    example_ini = """
[code_review]
question = Review this code.

[fill_in]
question = Fill in the parts marked with "..." according to the comments. Keep the comments except "...".

[whatswrong]
question = Identify errors (if any) with this code and suggest replacements. Just write out the code that needs to be changed,.

[didwemiss]
question = Did we miss anything? Be creative and thoughtful. Do not point out mundane things just for the sake of answering though.
model = gemma-2-9b
"""

    def override_model(self):
        return self._override_model

    def prompt(self):
        import configparser
        if self._user_question is None:
            # Read user-defined preset questions from ~/.config/ask/presets.ini using configparser
            config = configparser.ConfigParser()
            ini_path = "~/.config/ask/presets.ini"
            config.read(os.path.expanduser(ini_path))
            presets = config.sections()
            choices = {}
            models = {}
            for i, preset in enumerate(presets, 1):
                if preset == "defaults":
                    if "model" in config[preset]:
                        self._override_model = config[preset]["model"]
                    continue

                try:
                    choices[i] = config[preset]['question']
                    print(f"{i}. \033[1m{preset}\033[0m: {choices[i][:100]}")
                    models[i] = config[preset].get('model') # OK to be None
                except KeyError:
                    print(f"Error in {ini_path} at section {preset}")

            cache_dir = os.path.expanduser("~/.cache/ask")
            os.makedirs(cache_dir, exist_ok=True)
            history_file = os.path.join(cache_dir, "history.txt")

            # In addition to presets, show the last 3 entries from ~/.cache/ask/history.txt . These history choices are to be named 'a', 'b', 'c' (to separate them from the numeric ones)
            with open(history_file, "r") as f:
                history = f.readlines()
                for i, entry in enumerate(history[-3:], 1):
                    abc = chr(i + ord('a') - 1)
                    qqq = entry.strip().split('\t', 1)[-1]
                    print(f"{abc}. " + qqq)
                    choices[abc] = qqq

            print(f"m. input custom model")

            while True:
                user_input = input("Choose a preset (or type a custom question): ")
                if user_input.isdigit() and 1 <= int(user_input) <= len(presets):
                    self._user_question = choices[int(user_input)]
                    self._override_model = models[int(user_input)]
                elif user_input.strip() == "m": # mode to choose model
                    self._override_model = input("Model: ")
                    if (temp_glob := model_glob(self._override_model)):
                        print(f"Selecting model: {temp_glob[0]}")
                    else:
                        print("Warning: Cannot find suitable model")
                    continue
                elif user_input.strip() in choices.keys():
                    self._user_question = choices[user_input.strip()]
                else:
                    self._user_question = user_input
                break # continue is for looping the model choice logic

            # If the user inputs a single number, replace it with the preset value instead
            if self._user_question.isdigit() and 1 <= int(self._user_question) <= len(presets):
                self._user_question = config[presets[int(self._user_question) - 1]]['question']

            # Remember the question in ~/.cache/ask/history.txt
            with open(history_file, "a") as f:
                f.write(f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\t{self._user_question}\n")

        if len(self.user_prompt) < 4096:
            return f"{self._user_question}\n(Please be concise unless the answer requires in-depth analysis)\n--- Start of data ---\n\n{self.user_prompt}\n\n--- End of data ---\n"
        else:
            # For longer contexts, repeat the question/instruction at the end
            return f"{self._user_question}\n(Please be concise unless the answer requires in-depth analysis)\n--- Start of data ---\n\n{self.user_prompt}\n\n--- End of data ---\n\n{self._user_question}\n(Please be concise unless the answer requires in-depth analysis)\n"


class GitCommitSummarizePreset(Preset):
    def __init__(self, user_prompt, context):
        super().__init__(user_prompt)
        self.context = context
        self._system_message = "You are a helpful, thoughtful and creative AI assistant."

    name = "gitcommit"

    def postprocess(self, outs):
        outs = outs.replace('[end of text]', '').rstrip()
        return "\n".join(line.strip() if line.strip() == '' else '🤖 ' + line.rstrip() for line in outs.splitlines(keepends=False))

    def has_postprocess(self):
        return True

    def prompt(self):
        return f"""
Please write a summary of the changes as a git commit message. The first line must be very concise and short. Subsequent paragraph(s) should be concise, but make sure you mention all important and interesting points.

```
{self.user_prompt}
```

Please write a summary of the changes as a git commit message. The first line must be very concise and short. Subsequent paragraph(s) should be concise, but make sure you mention all important and interesting points.
"""


class SummarizePreset(Preset):
    def __init__(self, user_prompt, context):
        super().__init__(user_prompt)
        self.context = context
        self._system_message = "You are a helpful, thoughtful and creative AI assistant."

    name = "summarize"

    def prompt(self):
        return f"""
Please summarize the following text. Be concise (i.e. avoid superfluous writing), but make sure you mention all important and interesting points.

```
{self.user_prompt}
```

Please summarize the above text. Be concise (i.e. avoid superfluous writing), but make sure you mention all important and interesting points.
"""

class ExplainSourceCodePreset(Preset):
    def __init__(self, user_prompt, context):
        super().__init__(user_prompt)
        self.context = context
        self._system_message = "You are a helpful AI assistant."

    name = "sourcefile"
    def prompt(self):
        return f"""
Explain what this source code file is doing on a very high level. Do not
discuss implementation details. Just explain what it does to somebody who is
not familiar with the codebase (and not familiar with the class names and their
interactions etc.)

----

{self.user_prompt}

----

Explain what this source code file is doing on a very high level. Do not
discuss implementation details. Just explain what it does to somebody who is
not familiar with the codebase (and not familiar with the class names and their
interactions etc.)
"""

class ReviewPreset(Preset):
    def __init__(self, user_prompt, context):
        super().__init__(user_prompt)
        self.context = context
        self._system_message = "You are a helpful, thoughtful and creative AI assistant. Give concise answers unless the answer would be better with more detail."

    name = "review"

    def prompt(self):
        return f"Please review the following text. Point out (a) mistakes (if any), (b) suggestions for improvements, and (c) other comments that may be relevant. Be thoughtful and creative. Don't just make trivial comments on low hanging fruit. Be engaging. \n```{self.user_prompt}```\n"

class CodeReviewPreset(Preset):
    def __init__(self, user_prompt, context):
        super().__init__(user_prompt)
    name = "code_review"

    def prompt(self):
        return f"Please assume this is a code snippet in a github pull request. Please review the following code. Focus on potential problems. Because it is a snippet, do not be concerned with undefined or unknown references as long as they seem to be reasonable. Be concise in your answer.\n```{self.user_prompt}```\n"

class CodeGenerationPreset(Preset):
    name = "code_generation"
    def __init__(self, file_name, offset):
        super().__init__("")
        self.file_name = file_name
        self.offset = int(offset)

        # assert file size is less than 10kb
        assert os.path.getsize(self.file_name) < 50000
        self.content_bytes = open(self.file_name, "rb").read()

        # while self.content_bytes[self.offset] != ord(b"\n"):
            # self.offset += 1

    def path(self):
        return self.file_name
    def code_language(self):
        # XXX: The CodeGeeX4 model wants the language. We may or may not be
        # using this model, but the code seems generally useful enough.
        GUESSES = {
            ".py": "python",
            ".c": "c",
            ".cpp": "cpp",
            ".h": "cpp",
            ".hpp": "cpp",
            ".java": "java",
            ".js": "javascript",
            ".ts": "typescript",
            ".html": "html",
            ".css": "css",
            ".scss": "scss",
            ".sass": "sass",
            ".less": "less",
            ".php": "php",
            ".sql": "sql",
            ".rb": "ruby",
            ".rs": "rust",
            ".vim": "vimscript",
        }
        for x in range(1, 10):
            suffix = self.file_name[-x:]
            if suffix in GUESSES:
                return GUESSES[suffix]

        # Guess from shebang
        if self.content_bytes.startswith(b"#!"):
            shebang = self.content_bytes[:max(self.offset, 128)].split(b"\n")[0]
            if b"python" in shebang:
                return "python"
            if b"bash" in shebang:
                return "bash"
            if b"/sh" in shebang:
                return "bash"

    def prefix(self):
        return self.content_bytes[:self.offset].decode("utf-8")

    def suffix(self):
        return self.content_bytes[self.offset:].decode("utf-8")

class QwenFimMixin:
    def templated_prompt(self):
        return f"""
<|fim_prefix|>{self.prefix()}<|fim_suffix|>{self.suffix()}<|fim_middle|>
""".strip() + "\n"

    def postprocess(self, outs):
        ends = (' [end of text]', '[end of text]', )
        for end in ends:
            if end in outs:
                return outs.split(end)[0]
        return outs

    def has_postprocess(self):
        return True

class SweepNextEditV2FimMixin:
    def templated_prompt(self):
        file_path = self.path()

        suffix = self.suffix()
        post_lines = suffix.split("\n")
        if len(post_lines) > 150:
            suffix = "\n".join(post_lines[:150])

        prefix = self.prefix()
        pre_lines = prefix.split("\n")
        if len(pre_lines) > 150:
            prefix = "\n".join(pre_lines[-150:])

        did_pop_empty_lines_at_cursor = 0
        while pre_lines[-1].strip() == '':
            pre_lines.pop()
            did_pop_empty_lines_at_cursor += 1

        pre_block = pre_lines[-10:]
        post_block = post_lines[:10]
        last_line = pre_block[-1]

        # If we did pop an empty line, prefill the newline to force LLM to
        # start writing on the next line
        if did_pop_empty_lines_at_cursor:
            last_line += '\n'

        line_num = len(pre_lines) + 1

        def joiner(lines):
            return "\n".join(lines)

        # See https://huggingface.co/sweepai/sweep-next-edit-v2-7B/blob/main/inference.py for a reference implementation
        result = f"""
<|file_sep|>{file_path}
{prefix}
{suffix}
<|file_sep|>original/{file_path}:{line_num - len(pre_block)}:{line_num - len(pre_block) + len(post_block)}
{joiner(pre_block[:-1])}
{joiner(post_block)}
<|file_sep|>current/{file_path}:{line_num - len(pre_block)}:{line_num - len(pre_block) + len(post_block)}
{joiner(pre_block[:-1])}
{last_line}
{joiner(post_block)}
<|file_sep|>updated/{file_path}:{line_num - len(pre_block)}:{line_num - len(pre_block) + len(post_block)}
{joiner(pre_block[:-1])}
{last_line}
        """.strip()
        return result

    def has_postprocess(self):
        return True

    def postprocess(self, outs):
        ends = (' [end of text]', '[end of text]', )
        for end in ends:
            if end in outs:
                return outs.split(end)[0]
        return outs


class ChatMLTemplateMixin:
    def templated_prompt(self):
        if self.system_message():
            return f"""
<|im_start|>system
{self.system_message()}<|im_end|>
<|im_start|>user
{self.prompt()}<|im_end|>
<|im_start|>assistant
            """.strip() + "\n"
        else:
            return f"""
<|im_start|>user
{self.prompt()}<|im_end|>
<|im_start|>assistant
            """.strip() + "\n"

class InstructionTemplateMixin:
    def templated_prompt(self):
        return f"""

### Instruction:

{self.prompt()}

### Response:

"""

class Gemma2Mixin:
    def templated_prompt(self):
        return f"""<start_of_turn>user\n{self.prompt()}<end_of_turn>\n<start_of_turn>model\n"""

class Mistral3InstructTemplate:
    def templated_prompt(self):
        # wtf? If we really believe the chat_template above, this is the result. But it doesn't work.
        # return f"""\n    \n\n\n<s>\n\n    \n    \n        \n            [INST] {self.prompt()}[/INST]\n        \n    \n        """
        return f"""[SYSTEM_PROMPT]{self.system_message()}[/SYSTEM_PROMPT]\n[INST]{self.prompt()}[/INST]"""

class MlxArgumentConverter:

    @staticmethod
    def _extract_argument(haystack, needle, subsequent):
        ret = []
        keep = 0
        for arg in haystack:
            if arg == needle or keep > 0:
                ret.append(arg)
                if keep == 0:
                    keep = subsequent
                else:
                    keep -= 1
                    if keep <= 0:
                        break
        return ret

    # Hackish way to convert llama-cli arguments to mlx_lm.generate arguments
    def mlx_generate_arguments_from_llama_args(self, args):
        # We might need to manually add the start of whatever token though!
        mlx_args = ["mlx_lm.generate", "--ignore-chat-template"]
        mlx_args += MlxArgumentConverter._extract_argument(args, "--temp", 1)

        # It's unclear whether we should be using --max-tokens or --max-kv-size, the latter seems to imply rotating whatever, so maybe don't do that.
        mlx_args += ["--max-tokens", MlxArgumentConverter._extract_argument(args, "-c", 1)[-1]]

        mlx_args += ["--model", MlxArgumentConverter._extract_argument(args, "-m", 1)[-1].replace("--", "/").split(".mlx")[0]]

        mlx_args += ["--prompt", "-"]  # Feed it through stdin, hopefully it works.

        return mlx_args


class GLM45TemplateMixin(MlxArgumentConverter):
    def templated_prompt(self):
        return f"""
[gMASK]<sop>
<|system|>
{self.system_message()}
<|user|>
{self.prompt()}
/nothink
<|assistant|>
<think></think>
""".strip()

def mixer(clz1, clz2):
    class MixedClass(clz1, clz2):
        pass
    return MixedClass

NAME_MATCH_OVERRIDE = [
    ("gemma-2", Gemma2Mixin),
    ("GLM-4.5", GLM45TemplateMixin),
    ("starling", ChatMLTemplateMixin),  # Officially it's not ChatML, but it works. Officially, the prompt template looks like this: single_turn_prompt = f"GPT4 Correct User: {prompt}<|end_of_turn|>GPT4 Correct Assistant:"
    ("Mistral-Large-Instruct", Mistral3InstructTemplate),
    ]


FIM_MATCH_OVERRIDE = [
    ("Qwen2", QwenFimMixin),
    ("Qwen3", QwenFimMixin),
    ("Sweep", SweepNextEditV2FimMixin),
]

def read_prompt_file(prompt_file, ignore_prefix="#!", system_prefix="SYSTEM:", llamacpp_prefix="LLAMACPP_ARGS:", ask_prefix="ASK_ARGS:", user_prompt=None):
    lines = []
    system = []
    llamacpp = []
    ask = []
    with open(prompt_file, "r") as f:
        while line := f.readline():
            if line.startswith(ignore_prefix):
                if line.startswith(ignore_prefix + system_prefix):
                    system.append(line[len(ignore_prefix) + len(system_prefix):])
                elif line.startswith(ignore_prefix + ask_prefix):
                    ask += line[len(ignore_prefix) + len(ask_prefix):].strip().split()
                elif line.startswith(ignore_prefix + llamacpp_prefix):
                    llamacpp += line[len(ignore_prefix) + len(llamacpp_prefix):].strip().split()
                continue
            lines.append(line)

    content = "".join(lines)
    if user_prompt:
        if len(content) < 1024 * 8:
            user_final = user_prompt + "\n```\n" + content + "\n```\n"
        else:
            user_final = user_prompt + "\n```\n" + content + "\n```\n" + user_prompt
    else:
        user_final = content

    return {
        "user": user_final,
        "system": "".join(system).strip(),
        "llama.cpp": llamacpp,
        "ask_opts": ask,
        "is_file": True,
        }

def generate_options(cmd_opts, model_info, prompt, model_path, prompt_temp_path):
    orig_opts = cmd_opts
    cmd_opts = cmd_opts | (prompt.get("ask_opts") or {})

    results = [LLAMA_CPP_PATH, ]

    results.append("--no-escape")  # llama.cpp just doesn't do sane defaults...
    results.append("--no-conversation")  # llama.cpp just doesn't do sane defaults...
    results.append("--no-display-prompt")  # llama.cpp just doesn't do sane defaults...

    if cmd_opts.get("-t") is not None:
        temperature = float(cmd_opts.get("-t"))
    elif int(cmd_opts.get("-n") or 1) == 1 and prompt.get("is_file"):
        # Use 0 if we only run once on a file
        temperature = 0.0
    else:
        # Default to 0.3
        temperature = 0.3

    assert temperature >= 0
    results.append("--temp")
    results.append(str(temperature))

    if "-q" not in cmd_opts:
        # If not quiet mode, verbose prompt
        results.append("--verbose-prompt")

    results.append("-c")
    results.append(cmd_opts.get("-c", "0"))

    # Passthrough arguments
    if cmd_opts.get("-P"):
        results += cmd_opts.get("-P").strip().split()

    # If -n or --n-predict is not in the args, we add "--n-predict", "-2"
    if '-n' not in results and '--n-predict' not in results:
        results += ["--n-predict", "-2"] # -2 means fill context

    results += ["-m", model]

    if "-D" in cmd_opts:
        results += ["-f", "<placeholder>"]
    else:
        results += ["-f", temp_prompt_file.name]

    if cmd_opts.get("-d"):
        with tempfile.TemporaryFile() as tok_stderr:
            # Dynamically set the context size. But we need the user context size as a maximum value
            LLAMA_TOKENIZER = os.path.dirname(LLAMA_CPP_PATH) + os.path.sep + "llama-tokenize"
            tokenize_cmd = [LLAMA_TOKENIZER, "-m", model, "-f", temp_prompt_file.name, "--show-count", "--log-disable", "--ids"]
            tok_p = subprocess.Popen(tokenize_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=tok_stderr)
            tok_stdout, _ = tok_p.communicate()
            tok_stderr.seek(0)
            tok_stderr = tok_stderr.read()
            if tok_p.returncode == 0:
                tok_m = re.search(r"Total number of tokens: (\d+)", tok_stdout.decode("utf-8", errors="replace"))
                if tok_m:
                    computed_ctx_size = min(int(opts.get("-c") or 2147483647), int(tok_m.group(1)) + int(opts.get("-d", "1024")))
                    if model_info is not None and computed_ctx_size > model_info.context_length:
                        sys.stderr.write("Skipping due to context size overflow: have %d, need %d.\n" % (model_info.context_length, computed_ctx_size))
                        return None
                    else:
                        results += ["-c", "%d" % computed_ctx_size]

            else:
                sys.stderr.write("Error: cannot determine number of tokens in prompt!\n")
                sys.stderr.write("Command: %s\n" % " ".join(tokenize_cmd))
                sys.stderr.write("Exit code: %d\n" % tok_p.returncode)
                sys.stderr.write("Output: %s\n" % tok_stdout.decode("utf-8", errors="replace"))
                sys.stderr.write("Stderr: %s\n" % tok_stderr.decode("utf-8", errors="replace"))
                sys.exit(1)

    # Per file arguments
    results += prompt.get("llama.cpp") or []

    return results


from typing import Any, Mapping, Optional, Union
def apply_chat_template(
    template: str,
    messages: list[Mapping[str, Any]],
    *,
    extra: Mapping[str, Any],
) -> str:
    """Render ``template`` with ``messages`` and return the string.

    ``extra`` is passed through as additional Jinja2 variables, for
    template-specific options such as ``enable_thinking=False``.
    """
    noop_tags = ["generation", "foo", "bar"]  # any tags you want to ignore

    import jinja2
    import jinja2.ext
    import jinja2.nodes
    def _make_noop_extension():
        class NoopTags(jinja2.ext.Extension):
            tags = set(noop_tags)

            def parse(self, parser):
                token = next(parser.stream)          # the tag name, e.g. "generation"
                lineno, name = token.lineno, token.value
                end_name = f"end{name}"                     # e.g. "endgeneration"
                body = parser.parse_statements((f"name:{end_name}",), drop_needle=True)
                return jinja2.nodes.CallBlock(
                    self.call_method("_noop"), [], [], body
                ).set_lineno(lineno)

            @staticmethod
            def _noop(caller):
                return caller()

        return NoopTags

    env = jinja2.Environment( extensions=[_make_noop_extension(), jinja2.ext.loopcontrols])

    source = template
    try:
        compiled = env.from_string(source)
        return compiled.render(
            messages=messages,
            **extra,
        )
    except (jinja2.TemplateSyntaxError, jinja2.UndefinedError, ValueError) as exc:
        raise ValueError(f"failed to render chat template {template}: {exc}") from exc


if __name__ == "__main__":
    opt_list, args = getopt.getopt(sys.argv[1:], "DqhkP:C:c:d:t:f:o:p:m:n:x:X:T:vZ:")
    verbosity = opt_list.count(('-v', ''))
    opts = dict(opt_list)

    if "-h" in opts:
        print(__doc__)
        sys.exit(0)

    PRESETS = {}
    # loop through all classes in this file and add them to the presets
    import inspect
    for name, obj in inspect.getmembers(sys.modules[__name__]):
        if inspect.isclass(obj):
            if issubclass(obj, Preset) and obj != Preset:
                PRESETS[obj.name] = obj

    # Default to explain_this if we don't have a file. If we have a file it's better to assume the file contains a full prompt
    if opts.get("-p") is None:
        # The `ask` wrapper sets ASK_INVOKED_AS to the name it was invoked
        # as (ask/explain), since sys.argv[0] is always ask.py under uv run.
        preset = ExplainSourceCodePreset if "explain" in (os.environ.get("ASK_INVOKED_AS") or sys.argv[0]) else DefaultPreset
    else:
        p_option_string = opts.get("-p")
        preset = PRESETS.get(p_option_string)
        identifier = re.compile(r'^[a-zA-Z\-\_]+$')
        if preset is None and p_option_string is not None and not identifier.match(p_option_string):
            # Create a custom preset with the base custom preset
            class CustomPreset(CustomPresetBase):
                def __init__(self, prompt, context):
                    # Call parent class initializer with the string provided in -p
                    super().__init__(prompt, opts.get("-p"))
            preset = CustomPreset

    assert preset is not None

    user_prompt = None
    prompt_globs = []
    if opts.get("-f"):
        if preset is CodeGenerationPreset:
            user_prompt = opts.get("-f")
        else:
            prompt_globs = sorted(glob.glob(opts.get("-f")))
            if args:
                user_prompt = " ".join(args)
    elif args:
        user_prompt = " ".join(args)
    else:
        # if it's a terminal print the prompt
        if sys.stdin.isatty():
            print("What is your question?")
        user_prompt = sys.stdin.read()

    overrideTemplateMixIn = None

    context = opts.get("-C") or ""
    model_name = opts.get("-m") or DEFAULT_MODEL
    if preset in (AskUserPreset, CodeReviewPreset):
        model_name = DEFAULT_CODE_INSTRUCT_MODEL
    if preset in (CodeGenerationPreset,):
        model_name = DEFAULT_CODE_GENERATION_MODEL
        overrideTemplateMixIn = SweepNextEditV2FimMixin
    cmd_args = []

    gguf_info_cache = {}

    class ModelPlaceholder:
        pass

    assert_count = 0
    ggg = model_glob(model_name)
    if len(ggg) > 1:
        sys.stderr.write(f"Error: more than one model matched: {ggg}")
        sys.exit(1)
    for model in ggg or [model_name]:
        if '-of-000' in model and '01-of-000' not in model:
            # Only use the first shard
            continue
        assert_count += 1
        assert assert_count == 1, "We need to refactor this so that we don't iterate on the model since we actually don't need to"

        class GgufTemplateMixin(ChatMLTemplateMixin):
            model = None
            model_info = None

            def set_model(self, m):
                self.model = m

            def get_model_info(self):
                return self.model_info

            def templated_prompt(self):
                assert self.model is not None
                if not self.model.endswith(".gguf"):
                    print(f"No appropriate template found for {model}, falling back to ChatML")
                    sys.exit(1)
                    return super().templated_prompt()

                cache_key = "\0".join([self.model])
                header = gguf_info_cache.get(cache_key)

                if header is None:
                    import gguf_info
                    header = gguf_info.read_header(model, verbose=False)
                    gguf_info_cache[cache_key] = header
                    self.model_info = header

                # print(header.chat_template)

                if not header.chat_template:
                    if opts.get('-T') == 'REQUIRED':
                        print(f"No appropriate template found for {model}, exiting with error")
                        sys.exit(1)
                    print(f"No appropriate template found for {model}, falling back to ChatML")
                    return super().templated_prompt()

                import datetime
                def strftime_now(fmt="%Y-%m-%d %H:%M"):
                    return datetime.datetime.now().strftime(fmt)
                def raise_exception(e):
                    print(header.chat_template)
                    raise Exception(e)
                messages = [
                    {"role": "system", "content": str(cp.system_message())},
                    {"role": "user", "content": str(cp.prompt())},
                ]

                # See https://github.com/huggingface/transformers/blob/main/src/transformers/utils/chat_template_utils.py and
                # also common_chat_template_direct_apply_impl() of llama.cpp
                extra = {
                    "bos_token": '', # I think llama.cpp will just add it?
                    "tools": None,
                    "add_generation_prompt": True,
                    "strftime_now": strftime_now,
                    "raise_exception": raise_exception,
                }

                # Some templates complain if we define too many of these...
                if "enable_thinking" in header.chat_template:
                    extra["enable_thinking"] = False
                elif "reasoning_effort" in header.chat_template:
                    if 'hy4' in self.model.lower():
                        extra["reasoning_effort"] = "no_think"  # Model specific quirks
                    else:
                        extra["reasoning_effort"] = "low"
                elif "reasoning_strength" in header.chat_template:
                    extra["reasoning_strength"] = "low"
                else:
                    extra["enable_thinking"] = False

                return apply_chat_template(header.chat_template, messages, extra=extra)

        if overrideTemplateMixIn is None:
            for model_substring, tm in NAME_MATCH_OVERRIDE:
                if model_substring.lower() in model.lower():
                    overrideTemplateMixIn = tm
                    break
            else:
                if overrideTemplateMixIn is None:
                    overrideTemplateMixIn = GgufTemplateMixin

        class CurrentPromptTemplate(overrideTemplateMixIn, preset):
            pass

        for num_processed, prompt_file in enumerate(prompt_globs or [None,]):
            if num_processed >= int(opts.get("-Z") or 999999):
                print(f"Maximum files {num_processed} reached for this model, breaking")
                break

            if prompt_file is None:
                prompt = {"user":user_prompt}
            else:
                prompt = read_prompt_file(prompt_file, ignore_prefix=opts.get("-x") or "#!", user_prompt=user_prompt)

            if prompt.get("user") is None:
                continue

            cp = CurrentPromptTemplate(prompt.get("user"), context)
            sys_prompt = prompt.get("system")
            if sys_prompt:
                cp.set_system_message(sys_prompt)

            cp.set_model(model)

            written_temp_prompt_file = False
            with tempfile.NamedTemporaryFile(mode="w", delete=('-k' not in opts)) as temp_prompt_file:
                for infer_round in range(int(opts.get("-n") or 1)):
                    out_file = opts.get("-o")
                    if '-m' not in opts: # allow overriding the model if the user did not specify it.
                        if cp.override_model() is not None:
                            try:
                                try_model = model_glob(cp.override_model())[0]
                                if not os.path.isfile(try_model):
                                    raise Exception(try_model + " exists but is not a file?!")
                                model = try_model
                            except Exception as e:
                                sys.stderr.write(f"Error using {cp.override_model()} as model: {e}")
                                sys.stderr.write("\n")
                                sys.stderr.flush()
                    if out_file is not None:
                        out_file = (out_file.
                            replace('{n}', str(infer_round)).
                            replace('{m}', os.path.basename(model)).
                            replace('{f}', prompt_file))
                        if os.path.exists(out_file) and "-D" not in opts:
                            print(f"Skipping {out_file} as it already exists")
                            continue

                    if not written_temp_prompt_file:
                        # Create a temporary file for storing the prompt
                        templated_prompt = cp.templated_prompt()
                        temp_prompt_contents = io.StringIO()
                        temp_prompt_contents.write(templated_prompt)
                        # Try to fix an apparent llama.cpp bug where it chops off the last newline
                        if templated_prompt[-1] == "\n":
                            temp_prompt_contents.write("\n")
                        if extra := opts.get("-X"):
                            # Extra prompt as prefix of assistant output
                            temp_prompt_contents.write(extra)
                            if extra[-1] != "\n":
                                temp_prompt_contents.write("\n")
                        if verbosity >= 2:
                            print(temp_prompt_contents.getvalue())
                        temp_prompt_file.write(temp_prompt_contents.getvalue())
                        temp_prompt_file.flush()
                        written_temp_prompt_file = True

                    this_cmd = generate_options(opts, cp.get_model_info(), prompt, model, temp_prompt_file.name)
                    if this_cmd is None:
                        if out_file is not None:
                            with open(out_file, "w") as f:
                                f.write(f"Skipping due to some irrecoverable error when constructing the command. Placing placeholder file to avoid re-generation.")
                        continue


                    if verbosity > 0:
                        print("Original prompt file: ", prompt_file)

                    if "-D" in opts:
                        # Dry run only
                        print("DRY RUN:", this_cmd)
                        continue

                    with tempfile.TemporaryFile() as temp_stderr:
                        stderr_output = b""
                        if isinstance(cp, MlxArgumentConverter):
                            mlx_cmd = cp.mlx_generate_arguments_from_llama_args(this_cmd)
                            if verbosity > 0:
                                print(mlx_cmd)
                            temp_prompt_file.seek(0) # Reset to zero hopefully it can be read.
                            p = subprocess.Popen(mlx_cmd, stdin=temp_prompt_file, stdout=subprocess.PIPE, stderr=temp_stderr)

                        else:
                            if verbosity > 0:
                                print(this_cmd)
                            p = subprocess.Popen(this_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=temp_stderr)

                        if '-o' not in opts and not cp.has_postprocess():
                            while dat := p.stdout.read(1):
                                sys.stdout.buffer.write(dat)
                                sys.stdout.flush()

                        outs = p.communicate()
                        temp_stderr.seek(0)
                        stderr_output = temp_stderr.read()

                    # Check exit code
                    if p.returncode != 0:
                        sys.stderr.write("Error: " + stderr_output.decode("utf-8", errors="replace"))
                        sys.stderr.write("\n")
                        sys.stderr.flush()
                        sys.exit(1)
                    else:
                        outs_s = outs[0].decode("utf-8", errors="replace")
                        if cp.has_postprocess():
                            outs_s = cp.postprocess(outs_s)

                        if out_file is not None:
                            print(f"Writing result to: {out_file}")
                            with open(out_file, "w") as f:
                                f.write(outs_s)
                        else:
                            prompt_user = prompt.get("user")
                            if outs_s.startswith(prompt_user):
                                outs_s = outs_s[len(prompt_user):]
                                # This doesn't work at least in some models because <|im_end|>
                                # seems to be tokenized and stringified back to an empty string.
                                # Instead I just modified the llama.cpp code to just output the
                                # results.

                            print(outs_s)
else:
    print(__name__)

