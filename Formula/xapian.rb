class Xapian < Formula
  desc "C++ search engine library"
  homepage "https://xapian.org/"
  url "https://oligarchy.co.uk/xapian/2.2.1/xapian-core-2.2.1.tar.xz"
  sha256 "3e8bc925832ebb89e06dfb7f90af2be9ae08fe7c9e3f82601ddb9170557687f6"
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
    depends_on "zlib-ng-compat"
  end

  skip_clean :la

  resource "bindings" do
    url "https://oligarchy.co.uk/xapian/2.2.1/xapian-bindings-2.2.1.tar.xz"
    sha256 "89204205cb711b0b2ed53955ffc6b46c646c1a449c4da93abc1d4bbb9ae2e93a"

    livecheck do
      formula :parent
    end
  end

  deny_network_access!

  def install
    odie "bindings resource needs to be updated" if version != resource("bindings").version

    ENV["PYTHON"] = python3
    system "./configure", "--disable-silent-rules", *std_configure_args
    system "make", "install"

    resource("bindings").stage do
      ENV["XAPIAN_CONFIG"] = bin/"xapian-config"
      ENV.delete "PYTHONDONTWRITEBYTECODE" # makefile relies on install .pyc files

      site_packages = Language::Python.site_packages(python3)
      ENV.prepend_create_path "PYTHON3_LIB", prefix/site_packages

      ENV.append_path "PYTHONPATH", formula_opt_libexec("sphinx-doc")/site_packages
      ENV.append_path "PYTHONPATH", formula_opt_libexec("sphinx-doc")/"vendor"/site_packages

      system "./configure", "--disable-silent-rules", "--with-python3", *std_configure_args
      system "make", "install"
    end
  end

  test do
    system bin/"xapian-config", "--libs"
    system python3, "-c", "import xapian"
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any, tahoe: "9890b1ea76488e9c9e549a4125db9b4d75b9995714d3b5c6b56bf0d4f6e5214e"
  end

end
