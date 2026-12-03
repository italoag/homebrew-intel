class Cryptography < Formula
  desc "Cryptographic recipes and primitives for Python"
  homepage "https://cryptography.io/en/latest/"
  url "https://files.pythonhosted.org/packages/11/47/8efef61675188cc7d2c2aa1198510e945f09da25be72865373a39fc6e8d6/cryptography-51.0.0.tar.gz"
  sha256 "e0de4d4939458eb3e8efac86b398959959930babc6931572792f9ba8e5c5d47d"
  license any_of: ["Apache-2.0", "BSD-3-Clause"]
  compatibility_version 2
  head "https://github.com/pyca/cryptography.git", branch: "main"


  depends_on "italoag/intel/maturin" => :build
  depends_on "italoag/intel/pkgconf" => :build
  depends_on "italoag/intel/python-setuptools" => :build
  depends_on "italoag/intel/python@3.14" => [:build, :test]
  depends_on "italoag/intel/python@3.15" => [:build, :test]
  depends_on "italoag/intel/rust" => :build
  depends_on "italoag/intel/cffi"
  depends_on "italoag/intel/openssl@4"

  pypi_packages exclude_packages: ["cffi", "pycparser"]

  def install
    # TODO: Avoid building multiple times as binaries are already built in limited API mode
    python3_interpreters.each do |python3|
      system python3, "-m", "pip", "install", *std_pip_args, "."
    end
  end

  test do
    (testpath/"test.py").write <<~PYTHON
      from cryptography.fernet import Fernet
      key = Fernet.generate_key()
      f = Fernet(key)
      token = f.encrypt(b"homebrew")
      print(f.decrypt(token))
    PYTHON

    python3_interpreters.each do |python3|
      assert_match "b'homebrew'", shell_output("#{python3} test.py")
    end
  end

end
