"""Compile a fixture executable without Live.swift: cannot capture/inspect the Mac."""
from pathlib import Path
import importlib.util
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

NATIVE = Path(__file__).resolve().parents[1] / 'native/privacy'
FIXTURE = r'''
import Foundation
import CoreGraphics
import ImageIO

@main struct Fixture {
    static func main() async {
        let mode = CommandLine.arguments[1]
        do {
            try gate(accessibility: mode != "no-ax", recording: mode != "no-screen",
                     secureInput: mode == "secure-input", displayCount: mode == "multi" ? 2 : 1,
                     sessionActive: mode != "locked")
            let mask = try maskRole(mode == "unknown" ? "AXUnknown" :
                    mode == "empty-container" ? "AXGroup" : "AXTextField",
                    mode == "secure-focus" ? "AXSecureTextField" : nil,
                    focused: ["secure-focus", "text-focus"].contains(mode), hasChildren: false)
            if !mask { throw Denied() }
            let field = CGRect(x:10.5,y:5.5,width:2.25,height:1.25)
            func inspectFixtureTree(_ pass: Int) throws -> Tree<Int> {
                try inspectTree(root:0, focus: mode == "missing-focus" ? 99 : mode == "id-focus" ? 1 : 2, describe: { n,_ in
                    if mode == "incomplete-tree" && n == 1 { throw Denied() }
                    if n == 0 { return NodeInfo(role:"AXWindow", subrole:nil, children: mode == "cycle" ? [0] : [1,2]) }
                    if n == 1 && ["id-only", "id-focus"].contains(mode) {
                        return NodeInfo(role:"AXStaticText", subrole:nil, children:[], sensitiveID:sensitiveTag("UserPasswordControl"))
                    }
                    if n == 1 {
                        let secureSubrole = mode == "secure-subrole" || (mode == "became-secure" && pass == 2)
                        return NodeInfo(role:mode == "secure-role" ? "AXSecureTextField" : "AXTextField",
                                        subrole:secureSubrole ? "AXSecureTextField" : nil,
                                        children:mode == "focus-in-field" ? [2] : [])
                    }
                    return NodeInfo(role:"AXButton", subrole:nil, children:[])
                }, frame: { _ in field })
            }

            let id = try uniqueWindow([11] + (mode == "ambiguous-window" ? [12] : []))
            try confirmForemost(target:11, pid:10, layers: [
                WindowLayer(id:12, pid:mode == "own-overlay" ? 10 : 99, level:mode == "wrong-front" ? 0 : 3),
                WindowLayer(id:mode == "absent-target" ? 13 : 11, pid:10, level:0)])

            let w = mode == "unexpected-bitmap" ? 29 : 30, h = 18
            // Top rows red, bottom blue. Misplaced/inverted source is observable.
            let red: [UInt8] = [255,0,0], blue: [UInt8] = [0,0,255]
            let rgb: [UInt8] = (0..<h).flatMap { y in Array(repeating: y < 5 ? red : blue, count:w).flatMap{$0} }
            let image = CGImage(width:w,height:h,bitsPerComponent:8,bitsPerPixel:24,bytesPerRow:w*3,
                 space:CGColorSpace(name: CGColorSpace.sRGB)!,bitmapInfo:CGBitmapInfo(rawValue:0),
                 provider:CGDataProvider(data:Data(rgb) as CFData)!,decode:nil,shouldInterpolate:false,intent:.defaultIntent)!
            var inspections = 0
            let png = try await checkedCapture(inspect: {
                inspections += 1
                if mode == "ax-lost" && inspections == 2 { throw Denied() }
                let tree = try inspectFixtureTree(inspections)
                var state = Snapshot(displayID: 9, screen: CGRect(x:0,y:0,width:48,height:32), pid: 10,
                                     windowID: UInt32(id), window: CGRect(x:5,y:2,width:30,height:18), masks: tree.masks)
                if mode == "bad-field" { state.masks[0].origin.x = 1 }
                if mode == "nan" { state.masks[0].origin.y = .nan }
                if mode == "offscreen" { state.window.origin.x = -1 }
                if inspections == 2 {
                    if mode == "moved" { state.window.origin.x += 1 }
                    if mode == "changed-mask" { state.masks = [] }
                    if mode == "changed-window" { state.windowID += 1 }
                    if mode == "changed-display" { state.displayID += 1 }
                }
                return Observation(state: state,
                                   identity: mode == "focus-change" ? inspections : 0, target: 1)
            }, grab: { _ in
                // Broken geometry must stop before any image acquisition, even in memory.
                if ["bad-field","nan","offscreen","secure-role","secure-subrole","id-only"].contains(mode) { exit(2) }
                return image
            })
            if mode == "--capture-v2" { FileHandle.standardOutput.write(png); return }
            // Read the actual final PNG, not the mask list or intermediate context.
            let source = CGImageSourceCreateWithData(png as CFData,nil)!
            let out = CGImageSourceCreateImageAtIndex(source,0,nil)!
            let ctx = CGContext(data:nil,width:out.width,height:out.height,bitsPerComponent:8,bytesPerRow:out.width*4,
                   space:CGColorSpace(name:CGColorSpace.sRGB)!,bitmapInfo:CGImageAlphaInfo.noneSkipLast.rawValue)!
            ctx.draw(out,in:CGRect(x:0,y:0,width:out.width,height:out.height))
            FileHandle.standardOutput.write(Data(bytes:ctx.data!,count:out.width*out.height*4))
        } catch { exit(1) }
    }
}
'''


@unittest.skipUnless(sys.platform == 'darwin', 'Apple SDK required')
class NativeFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        d = Path(cls.temp.name)
        (d / 'Fixture.swift').write_text(FIXTURE)
        cls.exe = d / 'fixture'
        if not (NATIVE / 'Policy.swift').is_file():
            raise AssertionError('shared native privacy policy missing')
        subprocess.run(['/usr/bin/xcrun', 'swiftc', '-parse-as-library', str(NATIVE / 'Policy.swift'),
                        str(d / 'Fixture.swift'), '-o', str(cls.exe)], check=True, timeout=120)

    def run_fixture(self, mode):
        return subprocess.run([self.exe, mode], capture_output=True, timeout=5)

    def test_adapter_leaves_native_privacy_alert_policy_to_the_os(self):
        # Source check only; testing OS notices would require a live GUI session.
        self.assertNotRegex((NATIVE / 'Live.swift').read_text(), r'presenterOverlayPrivacyAlertSetting\s*=')

    def test_python_contract_through_real_fixture_subprocess(self):
        # Only substitute the executable; use the real pipe, PNG framing and wrapper.
        spec = importlib.util.spec_from_file_location('privacy_capture', NATIVE.parents[1] / 'privacy_capture.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with patch.object(module, '_HELPER', self.exe):
            png, mime = module.capture()
        self.assertEqual((mime, struct.unpack('>II', png[16:24])), ('image/png', (48,32)))

    def test_every_final_pixel_matches_top_left_desktop_and_padded_field(self):
        r = self.run_fixture('allowed')
        self.assertEqual(r.returncode, 0)

        self.assertEqual(len(r.stdout), 48*32*4)
        for y in range(32):
            for x in range(48):
                color = b'\x00\x00\x00'
                if 5 <= x < 35 and 2 <= y < 20 and not (7 <= x < 16 and 2 <= y < 10):
                    color = b'\xff\x00\x00' if y < 7 else b'\x00\x00\xff'
                i = (y*48+x)*4
                self.assertEqual(r.stdout[i:i+3], color, (x,y))

    def test_uncertain_fixture_emits_no_bytes(self):
        for mode in ('no-ax','no-screen','secure-input','multi','locked','unknown','empty-container',
                     'secure-focus','text-focus','bad-field','nan','offscreen','moved','changed-mask',
                     'changed-window','changed-display','unexpected-bitmap','ax-lost','focus-change',
                     'cycle','incomplete-tree','missing-focus','focus-in-field','ambiguous-window',
                     'own-overlay','wrong-front','absent-target','id-focus',
                     'id-only','secure-role','secure-subrole','became-secure'):
            with self.subTest(mode=mode):
                r = self.run_fixture(mode)
                self.assertEqual((r.returncode, r.stdout, r.stderr), (1,b'',b''))
