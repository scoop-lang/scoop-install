// A real replacement executable that delegates commands to the installer. Its
// version differs from the build under test, so the HTTP fixture can offer it.
mod installer {
    include!("../src/main.rs");

    pub fn run() {
        main();
    }
}

fn main() {
    let args: Vec<_> = std::env::args_os().collect();
    let name = std::path::Path::new(&args[0])
        .file_stem()
        .unwrap()
        .to_string_lossy();
    if name.starts_with("scoop-install") {
        if args.get(1).is_some_and(|arg| arg == "--version") {
            println!("scoop-install 99.0.0");
            return;
        }
        eprintln!("Running upgraded scoop-install test fixture");
        if let Ok(code) = std::env::var("SCOOP_INSTALL_TEST_EXIT") {
            std::process::exit(code.parse().unwrap());
        }
    }
    installer::run();
}
