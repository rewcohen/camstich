#pragma once

// shared-memory frame protocol with camstich.py (producer)
// header (64 B): magic 'CSVC', u32 version=1, u32 width, u32 height, u32 stride,
//                u32 fourcc('BGRA'), u64 frame_seq, u64 timestamp_100ns
// payload: two BGRA frame buffers, buffer index = frame_seq & 1
#pragma pack(push, 1)
struct CamStichShmHeader
{
	UINT32 magic;      // 'CSVC' = 0x43565343
	UINT32 version;
	UINT32 width;
	UINT32 height;
	UINT32 stride;
	UINT32 fourcc;
	volatile UINT64 frame_seq;
	UINT64 timestamp_100ns;
	BYTE reserved[24];
};
#pragma pack(pop)
static_assert(sizeof(CamStichShmHeader) == 64, "shm header must be 64 bytes");

#define CAMSTICH_SHM_MAGIC 0x43565343 // 'CSVC' little-endian
#define CAMSTICH_SHM_NAME L"Global\\CamStichVCamFrame"

class FrameGenerator
{
	UINT _width;
	UINT _height;
	ULONGLONG _frame;
	MFTIME _prevTime;
	UINT _fps;
	HANDLE _deviceHandle;
	wil::com_ptr_nothrow<ID3D11Texture2D> _texture;
	wil::com_ptr_nothrow<ID2D1RenderTarget> _renderTarget;
	wil::com_ptr_nothrow<ID2D1SolidColorBrush> _whiteBrush;
	wil::com_ptr_nothrow<IDWriteTextFormat> _textFormat;
	wil::com_ptr_nothrow<IDWriteFactory> _dwrite;
	wil::com_ptr_nothrow<IMFTransform> _converter;
	wil::com_ptr_nothrow<IWICBitmap> _bitmap;
	wil::com_ptr_nothrow<IMFDXGIDeviceManager> _dxgiManager;

	// shared memory (producer: camstich.py)
	HANDLE _section;
	BYTE* _view;
	SIZE_T _viewSize;
	UINT64 _lastSeq;
	ULONGLONG _lastSeqTick;
	ULONGLONG _lastOpenTick;
	std::vector<BYTE> _shmPixels; // last good frame, tightly packed BGRA
	UINT _shmWidth;
	UINT _shmHeight;
	int _lastHave;        // diagnostics: last haveFrame state (-1 unknown)
	ULONGLONG _genCount;  // diagnostics: Generate() invocations

	HRESULT CreateRenderTargetResources(UINT width, UINT height);
	bool EnsureSection();
	bool ReadSharedFrame(); // true => _shmPixels holds a fresh frame

public:
	FrameGenerator() :
		_width(0),
		_height(0),
		_frame(0),
		_fps(0),
		_deviceHandle(nullptr),
		_prevTime(MFGetSystemTime()),
		_section(nullptr),
		_view(nullptr),
		_viewSize(0),
		_lastSeq(0),
		_lastSeqTick(0),
		_lastOpenTick(0),
		_shmWidth(0),
		_shmHeight(0),
		_lastHave(-1),
		_genCount(0)
	{

	}

	~FrameGenerator()
	{
		if (_view)
		{
			UnmapViewOfFile(_view);
		}
		if (_section)
		{
			CloseHandle(_section);
		}
		if (_dxgiManager && _deviceHandle)
		{
			auto hr = _dxgiManager->CloseDeviceHandle(_deviceHandle); // don't report error at that point
			if (FAILED(hr))
			{
				WINTRACE(L"FrameGenerator CloseDeviceHandle: 0x%08X", hr);
			}
		}
	}

	HRESULT SetD3DManager(IUnknown* manager, UINT width, UINT height);
	const bool HasD3DManager() const;
	HRESULT EnsureRenderTarget(UINT width, UINT height);
	HRESULT Generate(IMFSample* sample, REFGUID format, IMFSample** outSample);
};
