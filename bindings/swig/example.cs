using Uspp;

// Application startup configures the runtime once; see generated-bindings.md.
using var project = Project.Open(args[0]);
project.Layers[0].Name = "Retouched";
project.Save(args[1]);
