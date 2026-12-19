# -*- coding: utf-8 -*-
"""Small stdlib HTML tree helpers for public search-result parsers."""
from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Callable, Dict, List, Optional, Union

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
BLOCK = {"div", "p", "li", "article", "section", "h2", "h3", "ul", "ol", "br"}


@dataclass
class Node:
    tag: str
    attrs: Dict[str, str]
    children: List[Union[str, "Node"]] = field(default_factory=list)

    def classes(self) -> set:
        return set((self.attrs.get("class") or "").lower().split())

    def text(self) -> str:
        chunks = []
        stack: List[Union[str, Node]] = [self]
        while stack:
            item = stack.pop()
            if isinstance(item, str):
                chunks.append(item)
            else:
                if item.tag in BLOCK:
                    chunks.append(" ")
                    stack.append(" ")
                stack.extend(reversed(item.children))
        return " ".join("".join(chunks).split())

    def walk(self):
        stack = [self]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(child for child in reversed(node.children) if isinstance(child, Node))


class ResultTreeParser(HTMLParser):
    """Collect only selected result roots, not the entire SERP DOM."""

    def __init__(self, select: Callable[[str, Dict[str, str]], bool]) -> None:
        super().__init__(convert_charrefs=True)
        self.select = select
        self.roots: List[Node] = []
        self._root: Optional[Node] = None
        self._stack: List[Node] = []

    def finish(self) -> None:
        if self._root is not None:
            self.roots.append(self._root)
            self._root = None
            self._stack = []

    def handle_starttag(self, tag, attrs):
        attr = {k: v or "" for k, v in attrs}
        if self.select(tag, attr):
            if self._root is not None:
                self.finish()
            self._root = Node(tag, attr)
            self._stack = [self._root]
            return
        if self._root is None:
            return
        node = Node(tag, attr)
        self._stack[-1].children.append(node)
        if tag not in VOID:
            self._stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self._root is None:
            return
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                if not self._stack:
                    self.finish()
                break

    def handle_data(self, data):
        if self._root is not None and self._stack:
            self._stack[-1].children.append(data)
