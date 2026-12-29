#!/usr/bin/env python3

########################
#     Verse Lingua     #
########################

import re
import os
import sys
import typing
import asyncio
import argparse

import rich.console
import rich.progress
import rich.panel
import rich.live
import rich.traceback
import rich_argparse

import playwright.async_api
import playwright_stealth_plugin

console = rich.console.Console()
rich.traceback.install(console=console, show_locals=True)
sys.stderr = open(os.devnull, "w")

BLANK_LINE = "\n"
BLANK_STRING = ""

CLIPBOARD_OVERRIDE = """
(() => {
    window.__capturedClipboard = "";
    const capture = (text) => { window.__capturedClipboard = String(text); };
    navigator.clipboard.writeText = async (text) => capture(text);
    navigator.clipboard.write = async (items) => {
        for (const item of items) {
            if (item.types.includes("text/plain")) {
                capture(await (await item.getType("text/plain")).text());
            }
        }
    };
    navigator.clipboard.readText = async () => window.__capturedClipboard;
    document.addEventListener("copy", (e) => {
        const selection = document.getSelection();
        if (selection) capture(selection.toString());
    });
})();
"""


@typing.overload
def read_file(file_path: str, mode: typing.Literal["r"]) -> str: ...
@typing.overload
def read_file(file_path: str, mode: typing.Literal["rb"]) -> bytes: ...


@typing.overload
def write_file(file_path: str, content: str, mode: typing.Literal["w"]) -> None: ...
@typing.overload
def write_file(file_path: str, content: str, mode: typing.Literal["a"]) -> None: ...
@typing.overload
def write_file(file_path: str, content: bytes, mode: typing.Literal["wb"]) -> None: ...
@typing.overload
def write_file(file_path: str, content: bytes, mode: typing.Literal["ab"]) -> None: ...


class custom_argument_parser(argparse.ArgumentParser):
    def error(self, message: str) -> typing.NoReturn:
        self.print_help()
        console.print("\n" + "#======#_#======#" + "\n")
        console.print(message.capitalize())
        sys.exit(2)


class custom_argument_namespace(argparse.Namespace):
    input_folder_path: str
    output_folder_path: str
    input_language: str
    output_language: str
    worker_count: int
    show_locals: bool


def input_folder_path_validator(input_folder_path: str) -> str:
    if not os.path.isdir(input_folder_path):
        raise argparse.ArgumentTypeError(f"Input Folder doesn't exists ! [INPUT FOLDER PATH: '{input_folder_path}']")
    if len(os.listdir(input_folder_path)) == 0:
        raise argparse.ArgumentTypeError(f"Input Folder is empty ! [INPUT FOLDER PATH: '{input_folder_path}']")
    return input_folder_path


def output_folder_path_validator(folder_path: str) -> str:
    if os.path.isdir(folder_path) and len(os.listdir(folder_path)) != 0:
        raise argparse.ArgumentTypeError(f"Output Folder isn't empty ! [OUTPUT FOLDER PATH: '{folder_path}']")
    return folder_path


def number_validator(number: str) -> int:
    try:
        value: int = int(number)
    except ValueError:
        raise argparse.ArgumentTypeError(f"Number must be integer ! [NUMBER: '{number}']")
    if value <= 0:
        raise argparse.ArgumentTypeError(f"Number must be  non-zero positive value ! [NUMBER: '{number}']")
    return value


argument_parser = custom_argument_parser(
    prog="verse-lingua",
    formatter_class=rich_argparse.RichHelpFormatter,
    description="Translate novel with Google Translate",
    epilog="No way Home !",
    add_help=False,
)

argument_parser.add_argument(
    "--input-folder-path",
    type=input_folder_path_validator,
    metavar="FOLDER_PATH",
    help="Folder Path for native novel chapter texts",
    required=True,
)

argument_parser.add_argument(
    "--output-folder-path",
    type=output_folder_path_validator,
    metavar="FOLDER_PATH",
    help="Folder Path for foreign novel chapter texts",
    required=True,
)

argument_parser.add_argument(
    "--input-language",
    type=str,
    metavar="LANG",
    default="auto",
    help="Language of input novels chapter texts",
)

argument_parser.add_argument(
    "--output-language",
    type=str,
    metavar="LANG",
    default="en",
    help="Language of output novels chapter texts",
)

argument_parser.add_argument(
    "--worker-count",
    type=number_validator,
    metavar="NUMBER",
    default=5,
    help="Number of workers for verse lingua",
)

argument_parser.add_argument(
    "--show-locals",
    action="store_true",
    help="Show local variables for rich.traceback",
)

argument_parser.add_argument(
    "--help",
    action="help",
    help="Show this help message and exit",
)

argument = argument_parser.parse_args(namespace=custom_argument_namespace())

rich.traceback.install(console=console, show_locals=argument.show_locals)


def read_file(file_path: str, mode: str) -> str | bytes:
    with open(file_path, mode) as file:
        return file.read()


def write_file(file_path: str, content: str | bytes, mode: str) -> None:
    with open(file_path, mode) as file:
        file.write(content)


def number_search(string: str) -> int:
    match = re.search(r"\d+", string)
    return int(match.group()) if match else 0


def split_text(text: str, limit: int) -> list[str]:
    chunks, chunk = [], ""
    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            raise Exception("Line can't be broken !")
        if len(chunk) + len(line) > limit:
            chunks.append(chunk)
            chunk = ""
        chunk += line
    if chunk:
        chunks.append(chunk)
    return chunks


async def translate_text(text: str) -> str:
    tab = await tab_queue.get()
    source_box = "textarea[aria-label='Source text']"
    copy_button = "button[aria-label='Copy translation']"
    clear_button = "button[aria-label='Clear source text']"
    try:
        await tab.fill(source_box, text)
        await tab.wait_for_selector(copy_button, state="visible")
        await tab.click(copy_button, delay=200)
        await asyncio.sleep(1.25)
        output = await tab.evaluate("window.__capturedClipboard")
        if not output or not output.strip():
            raise RuntimeError(f"Translation Failed ! [CHUNK START: '{text[:40]}']")
        return output
    finally:
        await tab.wait_for_selector(clear_button, state="visible")
        await tab.click(clear_button, delay=200)
        await asyncio.sleep(1.25)
        await tab_queue.put(tab)


async def translate(file_name: str, semaphore: asyncio.Semaphore) -> None:
    async with semaphore:
        input_file_path = os.path.join(argument.input_folder_path, file_name)
        output_file_path = os.path.join(argument.output_folder_path, file_name)
        native_text = read_file(input_file_path, "r")
        tasks = [translate_text(chunk.strip()) for chunk in split_text(native_text, 5000)]
        foreign_text = BLANK_LINE.join(await asyncio.gather(*tasks))
        write_file(output_file_path, foreign_text, "w")
        console.print(f"SUCCESS: {file_name}")
        progress.advance(task_id)


async def verse_lingua(file_names: list[str]) -> None:
    tasks = []
    semaphore = asyncio.Semaphore(argument.worker_count)
    for file_name in file_names:
        tasks.append(translate(file_name, semaphore))
    await asyncio.gather(*tasks)


async def main() -> None:
    global progress, task_id, tab_queue, browser
    os.makedirs(argument.output_folder_path, exist_ok=True)
    file_names = os.listdir(argument.input_folder_path)
    file_names.sort(key=number_search)
    progress = rich.progress.Progress()
    task_id = progress.add_task("TOTAL", total=len(file_names))
    async with playwright.async_api.async_playwright() as pcm:
        await playwright_stealth_plugin.async_apply(pcm)
        browser = await pcm.chromium.launch(headless=True)
        context = await browser.new_context()
        await context.add_init_script(CLIPBOARD_OVERRIDE)
        tab_queue = asyncio.Queue()
        for _ in range(argument.worker_count):
            tab = await context.new_page()
            await tab.goto(
                f"https://translate.google.com/?hl=en&sl={argument.input_language}&tl={argument.output_language}",
                wait_until="networkidle",
                timeout=120_000,
            )
            await tab_queue.put(tab)
        try:
            with rich.live.Live(rich.panel.Panel(progress, width=60), console=console):
                await verse_lingua(file_names)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
