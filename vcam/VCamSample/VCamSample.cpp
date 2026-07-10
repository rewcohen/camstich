// vcamctl — install/uninstall/host the CamStich native virtual camera.
//
//   vcamctl install    (elevated) copy DLL to Program Files, register COM server,
//                      create the virtual camera with System lifetime (persists
//                      across reboots, no resident process)
//   vcamctl uninstall  (elevated) remove the camera, unregister, delete files
//   vcamctl host       create the camera with Session lifetime and stay resident
//                      (fallback if System lifetime is unsupported)
//
#include "framework.h"
#include "tools.h"

// 6898b972-691e-46b6-86b6-300198109985 (CamStich)
static GUID CLSID_VCam = { 0x6898b972,0x691e,0x46b6,{0x86,0xb6,0x30,0x01,0x98,0x10,0x99,0x85} };

static const wchar_t* FRIENDLY_NAME = L"CamStich Camera";
static const wchar_t* INSTALL_DIR = L"C:\\Program Files\\CamStich";
static const wchar_t* DLL_NAME = L"CamStichVCam.dll";
static const wchar_t* DATA_DIR = L"C:\\ProgramData\\CamStich";

static void PrintHr(const wchar_t* what, HRESULT hr)
{
	wchar_t errorText[256]{};
	FormatMessageW(FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS, nullptr, hr, 0, errorText, _countof(errorText), nullptr);
	wprintf(L"%s: 0x%08X %s\n", what, hr, errorText);
}

static std::wstring InstalledDllPath()
{
	return std::wstring(INSTALL_DIR) + L"\\" + DLL_NAME;
}

typedef HRESULT(STDAPICALLTYPE* DllRegisterFn)();

static HRESULT CallDllEntry(const std::wstring& dllPath, const char* entry)
{
	auto mod = LoadLibraryW(dllPath.c_str());
	if (!mod)
	{
		auto hr = HRESULT_FROM_WIN32(GetLastError());
		PrintHr(L"LoadLibrary", hr);
		return hr;
	}

	auto fn = (DllRegisterFn)GetProcAddress(mod, entry);
	HRESULT hr = fn ? fn() : HRESULT_FROM_WIN32(GetLastError());
	FreeLibrary(mod);
	return hr;
}

static HRESULT CreateVCam(MFVirtualCameraLifetime lifetime, MFVirtualCameraAccess access, IMFVirtualCamera** vcam)
{
	auto clsid = GUID_ToStringW(CLSID_VCam);
	return MFCreateVirtualCamera(
		MFVirtualCameraType_SoftwareCameraSource,
		lifetime,
		access,
		FRIENDLY_NAME,
		clsid.c_str(),
		nullptr,
		0,
		vcam);
}

static int Install(const std::wstring& exeDir)
{
	// 1. files
	CreateDirectoryW(INSTALL_DIR, nullptr);
	CreateDirectoryW(DATA_DIR, nullptr); // camstich.py writes vcam.json here
	auto src = exeDir + L"\\" + DLL_NAME;
	auto dst = InstalledDllPath();
	if (!CopyFileW(src.c_str(), dst.c_str(), FALSE))
	{
		auto hr = HRESULT_FROM_WIN32(GetLastError());
		PrintHr(L"CopyFile (is vcamctl elevated? is the camera in use?)", hr);
		return 1;
	}
	wprintf(L"copied %s\n", dst.c_str());

	// 2. COM registration (HKLM, required for the Frame Server)
	auto hr = CallDllEntry(dst, "DllRegisterServer");
	if (FAILED(hr))
	{
		PrintHr(L"DllRegisterServer (requires elevation)", hr);
		return 1;
	}
	wprintf(L"registered COM server\n");

	// 3. create the virtual camera, persistent across reboots
	wil::com_ptr_nothrow<IMFVirtualCamera> vcam;
	hr = CreateVCam(MFVirtualCameraLifetime_System, MFVirtualCameraAccess_CurrentUser, &vcam);
	if (FAILED(hr))
	{
		PrintHr(L"MFCreateVirtualCamera(System, CurrentUser)", hr);
		hr = CreateVCam(MFVirtualCameraLifetime_System, MFVirtualCameraAccess_AllUsers, &vcam);
		if (FAILED(hr))
		{
			PrintHr(L"MFCreateVirtualCamera(System, AllUsers)", hr);
			wprintf(L"System lifetime unavailable — use 'vcamctl host' instead.\n");
			return 1;
		}
	}

	hr = vcam->Start(nullptr);
	if (FAILED(hr))
	{
		PrintHr(L"IMFVirtualCamera::Start", hr);
		return 1;
	}

	// do NOT Remove/Shutdown — releasing keeps the System-lifetime camera alive
	wprintf(L"'%s' installed. Check Device Manager > Cameras.\n", FRIENDLY_NAME);
	return 0;
}

static int Uninstall()
{
	// removing needs a handle: re-create with the same identity, then Remove
	for (auto access : { MFVirtualCameraAccess_CurrentUser, MFVirtualCameraAccess_AllUsers })
	{
		wil::com_ptr_nothrow<IMFVirtualCamera> vcam;
		auto hr = CreateVCam(MFVirtualCameraLifetime_System, access, &vcam);
		if (SUCCEEDED(hr))
		{
			hr = vcam->Remove();
			wprintf(L"Remove (access %d): 0x%08X\n", (int)access, hr);
		}
	}

	auto dst = InstalledDllPath();
	if (GetFileAttributesW(dst.c_str()) != INVALID_FILE_ATTRIBUTES)
	{
		auto hr = CallDllEntry(dst, "DllUnregisterServer");
		if (FAILED(hr))
			PrintHr(L"DllUnregisterServer", hr);
		else
			wprintf(L"unregistered COM server\n");

		if (!DeleteFileW(dst.c_str()))
			PrintHr(L"DeleteFile (retry after closing camera apps)", HRESULT_FROM_WIN32(GetLastError()));
		RemoveDirectoryW(INSTALL_DIR);
	}

	wprintf(L"uninstalled\n");
	return 0;
}

static int Host()
{
	wil::com_ptr_nothrow<IMFVirtualCamera> vcam;
	auto hr = CreateVCam(MFVirtualCameraLifetime_Session, MFVirtualCameraAccess_CurrentUser, &vcam);
	if (FAILED(hr))
	{
		PrintHr(L"MFCreateVirtualCamera(Session)", hr);
		return 1;
	}

	hr = vcam->Start(nullptr);
	if (FAILED(hr))
	{
		PrintHr(L"IMFVirtualCamera::Start (is CamStichVCam.dll registered? run 'vcamctl install')", hr);
		return 1;
	}

	wprintf(L"'%s' running (session lifetime). Press Enter to stop.\n", FRIENDLY_NAME);
	(void)getwchar();

	hr = vcam->Remove();
	wprintf(L"Remove: 0x%08X\n", hr);
	return 0;
}

int wmain(int argc, wchar_t** argv)
{
	WinTraceRegister();
	int ret = 2;

	winrt::init_apartment();
	if (SUCCEEDED(MFStartup(MF_VERSION)))
	{
		std::wstring exePath = wil::GetModuleFileNameW(nullptr).get();
		auto exeDir = exePath.substr(0, exePath.find_last_of(L'\\'));

		std::wstring cmd = argc > 1 ? argv[1] : L"";
		if (cmd == L"install")
			ret = Install(exeDir);
		else if (cmd == L"uninstall")
			ret = Uninstall();
		else if (cmd == L"host")
			ret = Host();
		else
			wprintf(L"usage: vcamctl install | uninstall | host\n");

		MFShutdown();
	}
	else
	{
		wprintf(L"MFStartup failed\n");
	}

	WinTraceUnregister();
	return ret;
}
