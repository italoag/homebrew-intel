class Localai < Formula
  desc "OpenAI alternative"
  homepage "https://localai.io"
  url "https://github.com/mudler/LocalAI/releases/download/v5.3.0/LocalAI-v5.3.0-source.tar.gz"
  sha256 "37cd9083eb18126773ded62830f90704b37612f98498db16f7648b808f781f16"
  license "MIT"
  revision 1
  head "https://github.com/mudler/LocalAI.git", branch: "master"


  depends_on "italoag/intel/go" => :build
  depends_on "italoag/intel/node" => :build
  depends_on "italoag/intel/protobuf" => :build
  depends_on "italoag/intel/protoc-gen-go" => :build
  depends_on "italoag/intel/protoc-gen-go-grpc" => :build

  allow_network_access! :test

  def fetch
    # Use local path as need to inject brew formulae paths later on
    ENV["GOPATH"] = buildpath/"go"

    system "go", "mod", "download"
    cd "core/http/react-ui" do
      system "npm", "ci", *std_npm_args(prefix: false)
    end
  end

  def install
    ENV["SDKROOT"] = MacOS.sdk_path if OS.mac?
    ENV["GOPATH"] = buildpath/"go"

    # Avoid `make install-go-tools` building protoc-gen-go*
    touch "install-go-tools"
    (buildpath/"go/bin").install_symlink formula_opt_bin("protoc-gen-go")/"protoc-gen-go"
    (buildpath/"go/bin").install_symlink formula_opt_bin("protoc-gen-go-grpc")/"protoc-gen-go-grpc"

    # Avoid `make protoc` downloading prebuilt protoc
    buildpath.install_symlink formula_opt_bin("protobuf")/"protoc"

    # Upstream only treats a `v`-prefixed version as a tagged release
    args = ["VERSION=v#{version}"] if build.stable?
    system "make", "build", *args
    bin.install "local-ai"
  end

  test do
    assert_match "v#{version}", shell_output("#{bin}/local-ai --version")

    addr = "127.0.0.1:#{free_port}"

    # The add-on owner opens `/` at startup, which the Linux test sandbox denies
    with_test_process(bin/"local-ai", "run", "--address", addr, "--addons-enabled=false") do
      sleep 5

      response = shell_output("curl -s -i #{addr}/readyz")
      assert_match "HTTP/1.1 200 OK", response
    end
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "896f6837f652c4b6739818b6c50d6a4a12a876e73ff8421d4bec79a57ff4d45c"
  end

end
