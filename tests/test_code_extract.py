"""Targeted unit tests for zero-dependency structural extractors (`engine/code_extract.py`)."""

from __future__ import annotations

import unittest

from engine.code_extract import (
    DEFAULT_REGISTRY,
    ExtractedFile,
    ExtractorRegistry,
    language_for_path,
)


class TestLanguageDetection(unittest.TestCase):
    def test_supported_and_unsupported_extensions(self) -> None:
        self.assertEqual(language_for_path("engine/app.py"), "python")
        self.assertEqual(language_for_path("ui/src/App.tsx"), "typescript")
        self.assertEqual(language_for_path("scripts/tool.mjs"), "javascript")
        self.assertEqual(language_for_path("src-tauri/src/lib.rs"), "rust")
        self.assertEqual(language_for_path("cmd/server.go"), "go")
        self.assertEqual(language_for_path("src/Main.java"), "java")
        self.assertEqual(language_for_path("lib/core.cpp"), "cpp")
        self.assertIsNone(language_for_path("README.md"))
        self.assertIsNone(language_for_path("package.json"))


class TestPythonAstExtractor(unittest.TestCase):
    def test_extracts_classes_methods_bases_imports_constants_and_scope(self) -> None:
        source = '''
from engine.base import BaseService as Svc
import os

MAX_RETRIES = 3
__all__ = ["Worker", "run_job"]

class Worker(Svc):
    def __init__(self, client: HttpClient) -> None:
        self.client = client

    def execute(self, validate) -> bool:
        validate()
        self.client.send()
        super().start()
        return helper_fn()

def helper_fn() -> bool:
    return True
'''
        res = DEFAULT_REGISTRY.extract("engine/worker.py", source)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertFalse(res.parse_error)
        self.assertEqual(res.backend, "python_ast")
        self.assertEqual(res.exports, ("Worker", "run_job"))

        by_qname = {s.qualified_name: s for s in res.symbols}
        self.assertIn("MAX_RETRIES", by_qname)
        self.assertEqual(by_qname["MAX_RETRIES"].kind, "constant")
        self.assertIn("Worker", by_qname)
        self.assertEqual(by_qname["Worker"].bases, ("Svc",))
        self.assertIn("Worker.execute", by_qname)
        self.assertEqual(by_qname["Worker.execute"].kind, "method")
        self.assertEqual(by_qname["Worker.execute"].container, "Worker")
        self.assertIn("helper_fn", by_qname)
        self.assertEqual(by_qname["helper_fn"].kind, "function")

        # Imports
        imp_stems = {i.target_stem for i in res.imports}
        self.assertIn("base", imp_stems)
        self.assertIn("os", imp_stems)

        # Calls & lexical scope flags
        exec_calls = [c for c in res.calls if c.caller_qname == "Worker.execute"]
        by_callee = {c.callee_name: c for c in exec_calls}
        self.assertTrue(by_callee["validate"].local_callee)
        self.assertTrue(by_callee["validate"].bare_call)
        self.assertIn("HttpClient.send", by_callee)
        self.assertTrue(by_callee["HttpClient.send"].member_call)
        self.assertIn("Svc.start", by_callee)
        self.assertIn("helper_fn", by_callee)
        self.assertTrue(by_callee["helper_fn"].bare_call)
        self.assertFalse(by_callee["helper_fn"].local_callee)

    def test_syntax_error_sets_parse_error_instead_of_raising(self) -> None:
        res = DEFAULT_REGISTRY.extract("broken.py", "def bad(:\n    pass\n")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertTrue(res.parse_error)
        self.assertEqual(res.symbols, ())


class TestMaskedStructuralExtractor(unittest.TestCase):
    def test_typescript_ignores_comments_and_strings_and_tracks_spans(self) -> None:
        source = '''
import { fetchJson } from "./api";
// class FakeInComment { run() {} }
const msg = "function notReal() { callFake(); }";

export interface Runner {
  run(): void;
}

export class JobRunner extends BaseRunner implements Runner {
  run(): void {
    this.prepare();
    fetchJson("/jobs");
  }

  prepare(): void {}
}

export const runAll = () => {
  const r = new JobRunner();
  r.run();
};
'''
        res = DEFAULT_REGISTRY.extract("ui/src/runner.ts", source)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertFalse(res.parse_error)
        self.assertEqual(res.backend, "masked_structural")

        by_qname = {s.qualified_name: s for s in res.symbols}
        self.assertNotIn("FakeInComment", by_qname)
        self.assertNotIn("notReal", by_qname)
        self.assertIn("Runner", by_qname)
        self.assertEqual(by_qname["Runner"].kind, "interface")
        self.assertIn("JobRunner", by_qname)
        self.assertEqual(by_qname["JobRunner"].bases, ("BaseRunner", "Runner"))
        self.assertIn("JobRunner.run", by_qname)
        self.assertEqual(by_qname["JobRunner.run"].container, "JobRunner")
        self.assertIn("runAll", by_qname)
        self.assertEqual(by_qname["runAll"].kind, "function")
        self.assertIn("JobRunner", res.exports)
        self.assertIn("runAll", res.exports)

        # Calls
        run_calls = {c.callee_name for c in res.calls if c.caller_qname == "JobRunner.run"}
        self.assertIn("JobRunner.prepare", run_calls)
        self.assertIn("fetchJson", run_calls)
        self.assertNotIn("callFake", run_calls)
        run_all_calls = {c.callee_name for c in res.calls if c.caller_qname == "runAll"}
        self.assertIn("JobRunner.run", run_all_calls)

    def test_rust_struct_trait_impl_and_methods(self) -> None:
        source = '''
use crate::sandbox::Guard;

pub trait Executor {
    fn execute(&self);
}

pub struct LocalRunner {}

impl Executor for LocalRunner {
    fn execute(&self) {
        self.run_inner();
        Guard::check();
    }
}

impl LocalRunner {
    fn run_inner(&self) {}
}
'''
        res = DEFAULT_REGISTRY.extract("src-tauri/src/runner.rs", source)
        self.assertIsNotNone(res)
        assert res is not None
        by_qname = {s.qualified_name: s for s in res.symbols}
        self.assertIn("Executor", by_qname)
        self.assertEqual(by_qname["Executor"].kind, "trait")
        self.assertIn("LocalRunner", by_qname)
        self.assertEqual(by_qname["LocalRunner"].bases, ("Executor",))
        self.assertIn("LocalRunner.execute", by_qname)
        self.assertIn("LocalRunner.run_inner", by_qname)
        exec_calls = {c.callee_name for c in res.calls if c.caller_qname == "LocalRunner.execute"}
        self.assertIn("LocalRunner.run_inner", exec_calls)
        self.assertIn("Guard.check", exec_calls)

    def test_go_and_java_and_cpp_extraction(self) -> None:
        go_src = '''
package srv
import "pkg/auth"
type Server struct {}
func (s *Server) Handle() {
    auth.Verify()
}
'''
        go_res = DEFAULT_REGISTRY.extract("cmd/server.go", go_src)
        assert go_res is not None
        self.assertIn("Server.Handle", {s.qualified_name for s in go_res.symbols})
        self.assertIn("auth", {i.target_stem for i in go_res.imports})

        java_src = '''
import com.app.Base;
public class Child extends Base {
    public void run() { helper(); }
    private void helper() {}
}
'''
        java_res = DEFAULT_REGISTRY.extract("src/Child.java", java_src)
        assert java_res is not None
        j_syms = {s.qualified_name: s for s in java_res.symbols}
        self.assertEqual(j_syms["Child"].bases, ("Base",))
        self.assertIn("Child.run", j_syms)

        cpp_src = '''
#include "base.hpp"
class Engine : public BaseEngine {};
int Engine::start() {
    init();
    return 0;
}
'''
        cpp_res = DEFAULT_REGISTRY.extract("src/engine.cpp", cpp_src)
        assert cpp_res is not None
        c_syms = {s.qualified_name: s for s in cpp_res.symbols}
        self.assertEqual(c_syms["Engine"].bases, ("BaseEngine",))
        self.assertIn("Engine.start", c_syms)

    def test_custom_backend_registration_precedence(self) -> None:
        class CustomBackend:
            name = "custom_ts"

            def supports(self, language: str) -> bool:
                return language == "python"

            def extract(self, rel_path: str, language: str, source: str) -> ExtractedFile:
                return ExtractedFile(rel_path=rel_path, language=language, backend=self.name)

        reg = ExtractorRegistry()
        reg.register(CustomBackend(), prepend=True)
        out = reg.extract("a.py", "def f(): pass\n")
        assert out is not None
        self.assertEqual(out.backend, "custom_ts")


if __name__ == "__main__":
    unittest.main()
