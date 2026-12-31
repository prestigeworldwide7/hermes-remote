"""Contract checks only; real vision inference lives in smoke.py."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import endpoint
import runner
from smoke import MODEL, image

SCHEMA = {'type':'object','properties':{'color':{'type':'string','enum':['red','blue']}},'required':['color'],'additionalProperties':False}


def payload(url):
    return dict(model=MODEL,tool_choice='required',tools=[dict(type='function',function=dict(name='report',parameters=SCHEMA))],messages=[dict(role='user',content=[dict(type='text',text='Which color?'),dict(type='image_url',image_url=dict(url=url))])])


class Contract(unittest.TestCase):
    def test_url_inputs_never_forwarded(self):
        for url in ['https://example.invalid/test.png','file:///picture.png','data:image/png;base64,AAAA','data:image/png;base64,!']:
            with self.subTest(url=url),self.assertRaises(ValueError):
                endpoint.prepare(payload(url))

    def test_worker_request_becomes_constrained_vision_request(self):
        url = image((0,0,255))
        f, req = endpoint.prepare(payload(url))
        self.assertEqual(f,{'report':SCHEMA})
        self.assertEqual(req['messages'][0]['content'][0]['image_url']['url'],url)
        self.assertEqual(req['response_format']['json_schema']['schema']['properties']['arguments'],SCHEMA)

    def test_unrepresentable_inference_never_becomes_tool_call(self):
        for finish, output in [('length','{"name":"report","arguments":{"color":"red"}}'),('stop','Red.'),('stop','{"name":"not_provided","arguments":{"color":"red"}}'),('stop','{"name":"report","arguments":{"color":"yellow"}}'),('stop','{"name":"report","arguments":{"color":"blue","color":"red"}}')]:
            with self.subTest(finish=finish,output=output),self.assertRaises(ValueError):
                endpoint.wrap({'choices':[{'finish_reason':finish,'message':{'content':output}}]},{'report':SCHEMA})



class Engine(unittest.TestCase):
    """Where llama-server comes from is the operator's choice, never a path in this file."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        # A check that fails must fail, never start a real model server.
        spawn = patch.object(runner.subprocess, 'Popen', side_effect=AssertionError('a contract test started a server'))
        spawn.start()
        self.addCleanup(spawn.stop)

    def binary(self, where, mode=0o755):
        folder = self.dir/where
        folder.mkdir()
        path = folder/'llama-server'
        path.write_text('#!/bin/sh\n')
        path.chmod(mode)
        return path

    def env(self, **values):
        return patch.dict(os.environ, values, clear=True)

    def test_the_named_engine_wins_over_the_search_path(self):
        named, found = self.binary('named'), self.binary('found')
        with self.env(HERMES_LOCAL_VISION_ENGINE=str(named), PATH=str(found.parent)):
            self.assertEqual(runner.engine(), named)

    def test_without_a_name_the_search_path_is_used(self):
        found = self.binary('found')
        with self.env(PATH=str(found.parent)):
            self.assertEqual(runner.engine(), found)

    def test_a_named_engine_that_is_missing_is_refused_not_replaced(self):
        found = self.binary('found')
        for wrong in (self.dir/'absent'/'llama-server', self.binary('plain', 0o644), self.dir):
            with self.subTest(wrong=wrong.name), self.env(HERMES_LOCAL_VISION_ENGINE=str(wrong), PATH=str(found.parent)), \
                    self.assertRaises(SystemExit) as stop:
                runner.engine()
            self.assertIn('HERMES_LOCAL_VISION_ENGINE', str(stop.exception))

    def test_no_engine_anywhere_says_how_to_name_one(self):
        with self.env(PATH=str(self.dir)), self.assertRaises(SystemExit) as stop:
            runner.engine()
        self.assertIn('HERMES_LOCAL_VISION_ENGINE', str(stop.exception))

    def test_ports_the_operator_reserves_are_refused_before_anything_starts(self):
        with self.env(HERMES_LOCAL_VISION_RESERVED_PORTS='5555, 6001'), patch.object(runner, 'engine') as engine:
            for port in (5555, 6001, 80, 70000):
                with self.subTest(port=port), self.assertRaises(SystemExit) as stop:
                    runner.serve(port)
                self.assertIn('non-reserved', str(stop.exception))
            engine.assert_not_called()

    def test_no_port_is_reserved_unless_the_operator_says_so(self):
        with self.env(), patch.object(runner, 'engine', side_effect=SystemExit('engine asked')) as engine, \
                self.assertRaises(SystemExit) as stop:
            runner.serve(5555)
        self.assertEqual(str(stop.exception), 'engine asked')
        engine.assert_called_once_with()

    def test_a_reserved_list_that_is_not_ports_is_refused(self):
        with self.env(HERMES_LOCAL_VISION_RESERVED_PORTS='5555;6001'), self.assertRaises(SystemExit) as stop:
            runner.serve(8080)
        self.assertIn('HERMES_LOCAL_VISION_RESERVED_PORTS', str(stop.exception))


if __name__=='__main__':
    unittest.main()
