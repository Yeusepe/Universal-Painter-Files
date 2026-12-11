using Uspp;

Project.Configure(args[0], args[1]);
if (args.Length == 6) Project.SourceReader(args[4], args[5]);
int expectedAssets=args.Length==6 ? 4 : 2;
using (var project = Project.Open(args[2]))
{
    using var layers = project.Layers;
    using var layer = layers[0];
    if (layer.Name != "Ink") throw new Exception("Layer name");
    layer.Name = "Generated object edit 🧪\0tail";
    layer.Set("opacity", 0.5);
    layer.Set("future:signed",long.MaxValue);
    layer.Set("future:unsigned",ulong.MaxValue);
    layer.Set("future:small",17);
    if (layer.Get("future:signed").Integer()!=long.MaxValue.ToString() || layer.Get("future:unsigned").Integer()!=ulong.MaxValue.ToString() || layer.Get("future:small").Integer()!="17") throw new Exception("Integer overload precision");
    layer.Set("future:integer", Value.FromInteger("340282366920938463463374607431768211463"));
    layer.Set("future:text", "prefix\0🧪suffix");
    layer.Set("future\0field", "exact");
    if (layer.Get("future\0field").Text() != "exact") throw new Exception("Embedded NUL field name");
    if (layer.Get("future:text").Text() != "prefix\0🧪suffix") throw new Exception("Embedded NUL text");
    using var bytes = new ByteBuffer(new byte[] {0,255,17});
    layer.Set("future:bytes", Value.FromBytes(bytes));
    using var future = project.Root.Get("future").Node();
    if (future.GetAt(0).Text() != "future") throw new Exception("Unknown feature");
    using var exact = Value.FromCbor(new ByteBuffer(Convert.FromHexString("a241000101a1666669656c640082f6f5")));
    if (exact.Get(Value.FromBytes(new ByteBuffer(new byte[] {0}))).Integer() != "1") throw new Exception("Binary map key");
    if (!exact.At(1).Get(Value.FromText("field\0")).At(0).IsNull()) throw new Exception("NUL map key/null");
    if (!exact.At(1).Get(Value.FromText("field\0")).At(1).Boolean()) throw new Exception("Boolean");
    layer.Set("future:structured",exact);
    future.SetAt(0,Value.FromText("first"));
    future.SetAt(1,Value.FromText("second"));
    if (future.GetAt(0).Text() != "first" || future.GetAt(1).Text() != "second") throw new Exception("Duplicate ordered fields");
    using var fields = layer.Native.Get("fields");
    if (fields.Size() < 4) throw new Exception("Ordered source fields");
    using var assets = project.Assets;
    if (assets.Count != expectedAssets) throw new Exception("Asset inventory");
    using var image = project.Asset("resources/sample.image");
    using var pixels = image.Image().Get("pixels").Bytes();
    if (!pixels.ToArray().SequenceEqual(new byte[] {10,20,30,255,40,50,60,128})) throw new Exception("Exact pixels");
    using var raw = image.Open();
    if (raw.Read(16).Count != 16) throw new Exception("Raw image stream");
    raw.Close();
    using var inventory = project.Inventory();
    if (inventory.Get("iter_datasets").Size() != expectedAssets) throw new Exception("All source datasets");
    // Page all object kinds, including strokes and unknown future features.
    string after = "";
    int points = 0;
    while (true)
    {
        using var page = project.Nodes(after, 256);
        if (page.Count == 0) break;
        foreach (Node node in page)
        {
            using (node)
            {
                after = node.Id;
                if (node.Kind == "stroke")
                {
                    using var pointsArray=node.Get("points");
                    using var arrayId=pointsArray.Get("id");
                    if (project.Find(arrayId.Text()).Size()!=1400) throw new Exception("Array reference resolution");
                    using var samples = node.Samples();
                    if (samples.Get("pressure").Size() != 1024) throw new Exception("Pen pressure");
                    points += 1024;
                    node.Get("points").At(0).Node().Set("pressure", 0.375);
                }
            }
        }
    }
    if (points != 1024) throw new Exception("Stroke coverage");
    project.Save(args[3]);
    project.Close();
    try { _ = layer.Name; throw new Exception("Closed node remained readable"); }
    catch (ApplicationException error) when (error.Message.Contains("closed")) { }
}
using (var edited = Project.Open(args[3]))
{
    using var layer = edited.Layers[0];
    if (layer.Name != "Generated object edit 🧪\0tail") throw new Exception("Saved Unicode/NUL name");
    if (layer.Get("future:integer").Integer() != "340282366920938463463374607431768211463") throw new Exception("Exact integer");
    if (!layer.Get("future:bytes").Bytes().ToArray().SequenceEqual(new byte[] {0,255,17})) throw new Exception("Exact bytes");
    if (layer.Get("opacity").Number() != 0.5) throw new Exception("Saved opacity");
    if (layer.Get("future:text").Text() != "prefix\0🧪suffix") throw new Exception("Saved embedded NUL text");
    if (layer.Get("future:structured").Get(Value.FromBytes(new ByteBuffer(new byte[] {0}))).Integer() != "1") throw new Exception("Saved structured values");
    edited.Close();
}
Node orphan;
using (var project = Project.Open(args[2])) { orphan = project.Layers[0]; }
try { _ = orphan.Name; throw new Exception("Disposal did not close the project"); }
catch (ApplicationException error) when (error.Message.Contains("closed")) { }
orphan.Dispose();
Console.WriteLine("Generated objects: open, properties, all nodes, pen values, assets, exact edits and save/reopen passed");
