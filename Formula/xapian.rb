class Xapian < Formula
  desc "C++ search engine library"
  homepage "https://xapian.org/"
  url "https://oligarchy.co.uk/xapian/2.2.0/xapian-core-2.2.0.tar.xz"
  sha256 "9b6dafef9fbdb20a49c7a918279fb3acefa2a9d7cb2b5ffd06846d4cf345f595"
  license "GPL-2.0-or-later"
  version_scheme 1
  compatibility_version 1

  livecheck do
    url "https://xapian.org/download"
    regex(/href=.*?xapian-core[._-]v?(\d+(?:\.\d+)+)\.t/i)
  end


  depends_on "italoag/intel/python@3.15" => [:build, :test]
  depends_on "italoag/intel/sphinx-doc" => :build

  on_linux do
    depends_on "util-linux"
    depends_on "zlib-ng-compat"
  end

  skip_clean :la

  resource "bindings" do
    url "https://oligarchy.co.uk/xapian/2.2.0/xapian-bindings-2.2.0.tar.xz"
    sha256 "2ecdd328a65fdd8b979ef27cece619c21e73fac068ff2bd8dc3e46f60b5a1f10"

    livecheck do
      formula :parent
    end
  end

  deny_network_access!

  def install
    odie "bindings resource needs to be updated" if version != resource("bindings").version

    ENV["PYTHON"] = python3
    system "./configure", *std_configure_args, "--disable-silent-rules"
    system "make", "install"

    resource("bindings").stage do
      ENV["XAPIAN_CONFIG"] = bin/"xapian-config"
      ENV.delete "PYTHONDONTWRITEBYTECODE" # makefile relies on install .pyc files

      site_packages = Language::Python.site_packages(python3)
      ENV.prepend_create_path "PYTHON3_LIB", prefix/site_packages

      ENV.append_path "PYTHONPATH", formula_opt_libexec("sphinx-doc")/site_packages
      ENV.append_path "PYTHONPATH", formula_opt_libexec("sphinx-doc")/"vendor"/site_packages

      system "./configure", *std_configure_args, "--disable-silent-rules", "--with-python3"
      system "make", "install"
    end
  end

  test do
    system bin/"xapian-config", "--libs"
    system python3, "-c", "import xapian"
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any, tahoe: "2ba8e833489a1bd881ca03b6f9e8ac6f7bc36894cb3592b065b2aaad5463e152"
  end

end
