class Localai < Formula
  desc "OpenAI alternative"
  homepage "https://localai.io"
  url "https://github.com/mudler/LocalAI/releases/download/v5.2.0/LocalAI-v5.2.0-source.tar.gz"
  sha256 "70a69b7b03bb3176bff1e763363215905f0272a9ad762e2b0bc8280164add0f8"
  license "MIT"
  head "https://github.com/mudler/LocalAI.git", branch: "master"


  depends_on "italoag/intel/go" => :build
  depends_on "italoag/intel/node" => :build
  depends_on "italoag/intel/protobuf" => :build
  depends_on "italoag/intel/protoc-gen-go" => :build
  depends_on "italoag/intel/protoc-gen-go-grpc" => :build

  def install
    ENV["SDKROOT"] = MacOS.sdk_path if OS.mac?

    system "make", "build", "VERSION=#{version}"
    bin.install "local-ai"
  end

  test do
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
    sha256 cellar: :any_skip_relocation, tahoe: "492a876ef21e5c14e4f2eeaabe3720525d1198f30003f6ee48ec73a700ebf85d"
  end

end
