import importlib.util
from pathlib import Path
import tempfile
import threading
import unittest

import uspp
from uspp import Limits, USPPError
from .embedded_fixtures import embedded_archive, URL, TOKEN
from .native_image_fixtures import native_image_blob


HAS_IMAGES = all(importlib.util.find_spec(name) is not None for name in ('lz4', 'pyspng'))


@unittest.skipUnless(HAS_IMAGES, 'Install the images extra')
class AssetTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.pixels = bytes((30,20,10,255,60,50,40,128))
        self.source = embedded_archive(self.base, payload=native_image_blob('BGRA8',self.pixels),
            extra_datasets={'future/resource':b'\0opaque\xff'})

    def test_raw_unknown_image_url_and_png_share_the_existing_codecs(self):
        import pyspng
        before = self.source.read_bytes()
        with uspp.open(self.source) as project:
            self.assertIn('future/resource', {asset.id for asset in project.assets})
            asset = project.asset(URL)
            self.assertEqual(asset.id, 'resources/'+TOKEN)
            self.assertEqual(asset.kind,'image')
            image = asset.image()
            expected = bytes((10,20,30,255,40,50,60,128))
            self.assertEqual(image.pixels,expected)
            with self.assertRaises(USPPError):
                asset.export(self.base/'unasserted.png',format='png')
            self.assertFalse((self.base/'unasserted.png').exists())
            output = asset.export(self.base/'numeric.png',format='png',alpha='straight')
            decoded = pyspng.c.spng_decode_image_bytes(output.read_bytes(),pyspng.c.SPNG_FMT_RGBA8,0)
            self.assertEqual(decoded.tobytes(), expected)
            asset.export(self.base/'pixels.bin',format='pixels')
            self.assertEqual((self.base/'pixels.bin').read_bytes(),expected)
            unknown = project.asset('future/resource')
            unknown.export(self.base/'unknown.bin')
            self.assertEqual((self.base/'unknown.bin').read_bytes(),b'\0opaque\xff')
            with self.assertRaises(USPPError):
                unknown.export(self.base/'unknown.bin')
        self.assertEqual(self.source.read_bytes(),before)
        with self.assertRaises(ValueError):
            asset.read()

    def test_half_float_samples_remain_exact_and_png_does_not_quantize(self):
        pixels = bytes(range(16))
        source = embedded_archive(self.base,name='float.uspp',payload=native_image_blob('RGBA16F',pixels))
        with uspp.open(source) as project:
            asset = project.asset(URL)
            self.assertEqual(asset.image().pixels,pixels)
            asset.export(self.base/'half.bin',format='pixels')
            self.assertEqual((self.base/'half.bin').read_bytes(),pixels)
            with self.assertRaises(USPPError) as caught:
                asset.export(self.base/'half.png',format='png')
            self.assertEqual(caught.exception.code,'IMAGE_PNG_UNSUPPORTED')
            self.assertFalse((self.base/'half.png').exists())

    def test_integer_image_accepts_and_retains_an_empty_optional_icc_field(self):
        import struct
        values = (1, 2, 3, 65535, 4, 5, 6, 65535)
        source = embedded_archive(self.base,name='icc.uspp',payload=native_image_blob('RGBA16',
            struct.pack('<8H',*values),changes={'ICCdataSize':0}))
        with uspp.open(source) as project:
            image = project.asset(URL).image()
            self.assertEqual(image.pixels,struct.pack('>8H',*values))
            self.assertEqual(image.header['ICCdataSize'],0)

    def test_luminance8_and_float32_keep_exact_samples(self):
        import pyspng
        import struct
        for layout,pixels in (('LUM8',b'\0\xff'),('RGBA32F',struct.pack('<8I',0,0x7fc01234,0x3f800000,0xff800000,1,2,3,4))):
            with self.subTest(layout=layout):
                source=embedded_archive(self.base,name=layout+'.uspp',payload=native_image_blob(layout,pixels,changes={'ICCdataSize':0}))
                with uspp.open(source) as project:
                    image=project.asset(URL).image()
                    self.assertEqual(image.pixels,pixels)
                    if layout=='LUM8':
                        decoded=pyspng.c.spng_decode_image_bytes(image.to_png(),pyspng.c.SPNG_FMT_G8,0)
                        self.assertEqual(decoded.tobytes(),pixels)
                    else:
                        with self.assertRaises(USPPError):
                            image.to_png()

    def test_source_index_exposes_words_and_references_without_assembling_pixels(self):
        import struct
        raw=struct.pack('>8sIII',b'.S4TID..',9,7,2)
        for x,y,name in ((0,1,b'child.image'),(2,3,b'missing.image')):
            raw+=struct.pack('>III',x,y,len(name))+name
        source=embedded_archive(self.base,name='index.uspp',payload=raw,
            extra_datasets={'resources/child.image':native_image_blob('LUM8',b'\0\xff')})
        with uspp.open(source) as project:
            index=project.asset(URL)
            (first,child),(second,missing)=index.tiles
            self.assertEqual((first,second),((0,1),(2,3)))
            self.assertIsNone(missing)
            self.assertEqual(child.image().pixels,b'\0\xff')
            self.assertIsNone(child.tiles)
            with self.assertRaises(USPPError) as caught:
                index.image()
            self.assertEqual(caught.exception.code,'IMAGE_TILED')
            index.export(self.base/'index.bin')
            self.assertEqual((self.base/'index.bin').read_bytes(),raw)
        broken=embedded_archive(self.base,name='broken-index.uspp',payload=raw[:-1])
        with uspp.open(broken) as project:
            with self.assertRaises(USPPError):
                project.asset(URL).tiles

    def test_source_profiles_alpha_variant_and_unknown_luminance_order_are_preserved(self):
        profile=b'independent opaque ICC bytes\0\xff'
        source=embedded_archive(self.base,name='profile.uspp',payload=native_image_blob('BGRA8',self.pixels,
            changes={'alphaFormat':1},icc_profile=profile))
        with uspp.open(source) as project:
            image=project.asset(URL).image()
            self.assertEqual(image.icc_profile,profile)
            self.assertEqual(image.header['alphaFormat'],1)
        source=embedded_archive(self.base,name='lum-native.uspp',payload=native_image_blob('LUM16',b'\x12\x34\x56\x78',changes={'flags':0}))
        with uspp.open(source) as project:
            image=project.asset(URL).image()
            self.assertEqual(image.pixels,b'\x12\x34\x56\x78')
            with self.assertRaises(USPPError):
                image.to_png()

    def test_missing_assets_limits_and_cancellation_leave_no_output(self):
        with uspp.open(self.source) as project, self.assertRaises(USPPError):
            project.asset('/outside/project.png')
        with uspp.open(self.source,limits=Limits(max_pixels=1)) as project, self.assertRaises(USPPError) as caught:
            project.asset(URL).image()
        self.assertEqual(caught.exception.code,'LIMIT')
        cancel = threading.Event()
        with uspp.open(self.source,cancel=cancel) as project:
            asset = project.asset(URL)
            cancel.set()
            with self.assertRaises(USPPError):
                asset.export(self.base/'cancelled.bin')
            self.assertFalse((self.base/'cancelled.bin').exists())

    def test_malformed_images_fail_without_escaping_the_decoder(self):
        blob=native_image_blob('BGRA8',self.pixels)
        damaged=[blob[:n] for n in range(len(blob))]+[blob+b'x']+[
            native_image_blob('BGRA8',self.pixels,**bad) for bad in (dict(changes={'width':3}),dict(changes={'height':-1}),
                dict(changes={'format':'NEW'}),dict(changes={'version':'v3'}),dict(rename={'pitch':'width'}),
                dict(nulls=('width',)),dict(compressed=b'\xff\xff'))]
        for data in damaged:
            with self.assertRaises(USPPError):
                uspp.image.decode(data)

    def test_references_are_listed_and_lead_to_their_assets(self):
        with uspp.open(self.source) as project:
            reference,=project.references
            self.assertEqual((reference.kind,reference.resource),('image',URL))
            self.assertEqual(project.asset(reference.resource).id,'resources/'+TOKEN)


if __name__ == "__main__":
    unittest.main()
