// This Source Code Form is subject to the terms of the bCDDL, v. 1.1.
// If a copy of the bCDDL was not distributed with this
// file, You can obtain one at http://beamng.com/bCDDL-1.1.txt

#include "BngVehicleMeshComponent.h"

#include "Algo/BinarySearch.h"
#include "BngVehicleMeshRender.h"
#include "PackedNormal.h"

namespace
{
    constexpr double BoundsPadding = 100.0;
    constexpr int32 MaxMeshVertices = 10000000;
    constexpr int32 MaxMeshIndices = 30000000;
    constexpr int32 MaxSkinNodes = 100000;

    template <typename T>
    bool CheckByteLength(int32 Count)
    {
        return Count > 0 && static_cast<int64>(Count) * static_cast<int64>(sizeof(T)) <= MAX_int32;
    }

    template <typename T>
    TArrayView<const T> MakeCheckedView(int64 Address, int32 Count)
    {
        if (!Address || !CheckByteLength<T>(Count))
        {
            return {};
        }
        return TArrayView<const T>(reinterpret_cast<const T*>(Address), Count);
    }

    bool IndicesAreValid(TArrayView<const uint32> Indices, int32 VertexCount)
    {
        const uint32 MaxVertex = static_cast<uint32>(VertexCount);
        for (uint32 Index : Indices)
        {
            if (Index >= MaxVertex)
            {
                return false;
            }
        }
        return true;
    }

    bool SkinVerticesAreValid(TArrayView<const FBngSkinVertex> SkinView, int32 NodeCount)
    {
        const uint32 MaxNode = static_cast<uint32>(NodeCount);
        for (const FBngSkinVertex& Vertex : SkinView)
        {
            if (Vertex.Nodes[0] >= MaxNode || Vertex.Nodes[1] >= MaxNode || Vertex.Nodes[2] >= MaxNode
                || (Vertex.Nodes[3] != 0xffffffffu && Vertex.Nodes[3] >= MaxNode))
            {
                return false;
            }
        }
        return true;
    }

    FBox PaddedBounds(const FVector3f* Positions, int32 Count)
    {
        double MaxRadiusSq = 0.0;
        for (int32 Index = 0; Index < Count; ++Index)
        {
            const FVector Pos(Positions[Index]);
            MaxRadiusSq = FMath::Max(MaxRadiusSq, Pos.SizeSquared());
        }
        const double Extent = FMath::Sqrt(MaxRadiusSq) + BoundsPadding;
        return FBox(FVector(-Extent), FVector(Extent));
    }

    void ExpandBoundsWithNodes(FBox& Bounds, const TArray<float>& Nodes)
    {
        FBox NodeBounds(ForceInit);
        for (int32 Index = 0; Index + 2 < Nodes.Num(); Index += 3)
        {
            NodeBounds += FVector(Nodes[Index], Nodes[Index + 1], Nodes[Index + 2]);
        }
        if (NodeBounds.IsValid)
        {
            Bounds += NodeBounds.ExpandBy(BoundsPadding);
        }
    }

    bool SectionsAreValid(const TArray<FBngVehicleMeshSection>& Sections, int32 VertexCount, int32 IndexCount)
    {
        for (const FBngVehicleMeshSection& Section : Sections)
        {
            if (Section.FirstIndex < 0 || Section.NumTriangles <= 0
                || Section.FirstIndex + Section.NumTriangles * 3 > IndexCount
                || Section.MinVertexIndex < 0 || Section.MinVertexIndex > Section.MaxVertexIndex
                || Section.MaxVertexIndex >= VertexCount)
            {
                return false;
            }
        }
        return true;
    }

    uint32 PackNormal(const FVector4f& Vector)
    {
        return FPackedNormal(Vector).Vector.Packed;
    }

    template <typename T>
    void CopyView(TArray<uint8>& Dest, TArrayView<const T> Source)
    {
        Dest.SetNumUninitialized(Source.Num() * sizeof(T));
        FMemory::Memcpy(Dest.GetData(), Source.GetData(), Dest.Num());
    }

    template <typename T>
    TArray<T> TypedCopy(const TArray<uint8>& Source)
    {
        return TArray<T>(reinterpret_cast<const T*>(Source.GetData()), Source.Num() / sizeof(T));
    }

    bool TimesAreStrictlyIncreasing(TArrayView<const double> Times)
    {
        for (int32 Index = 1; Index < Times.Num(); ++Index)
        {
            if (Times[Index] <= Times[Index - 1])
            {
                return false;
            }
        }
        return true;
    }

    void DeleteResourcesOnRenderThread(FBngVehicleMeshResources* Resources)
    {
        if (IsInRenderingThread())
        {
            delete Resources;
            return;
        }

        ENQUEUE_RENDER_COMMAND(BngLinkDeleteVehicleMesh)(
            [Resources](FRHICommandListImmediate&) { delete Resources; });
    }
}

UBngVehicleMeshComponent::UBngVehicleMeshComponent()
{
    PrimaryComponentTick.bCanEverTick = false;
    ShadowCacheInvalidationBehavior = EShadowCacheInvalidationBehavior::Always;
}

bool UBngVehicleMeshComponent::InitMesh(int32 VertexCount, int64 PositionsAddress, int64 NormalsAddress,
    int64 TangentsAddress, int64 UVsAddress, int32 IndexCount, int64 IndicesAddress,
    const TArray<FBngVehicleMeshSection>& Sections)
{
    if (VertexCount <= 0 || VertexCount > MaxMeshVertices || IndexCount <= 0 || IndexCount > MaxMeshIndices
        || (IndexCount % 3) != 0 || Sections.IsEmpty() || !SectionsAreValid(Sections, VertexCount, IndexCount))
    {
        return false;
    }

    const TArrayView<const FVector3f> Positions = MakeCheckedView<FVector3f>(PositionsAddress, VertexCount);
    const TArrayView<const FVector3f> Normals = MakeCheckedView<FVector3f>(NormalsAddress, VertexCount);
    const TArrayView<const FVector4f> Tangents = MakeCheckedView<FVector4f>(TangentsAddress, VertexCount);
    const TArrayView<const FVector4f> UVs = MakeCheckedView<FVector4f>(UVsAddress, VertexCount);
    const TArrayView<const uint32> Indices = MakeCheckedView<uint32>(IndicesAddress, IndexCount);
    if (Positions.IsEmpty() || Normals.IsEmpty() || Tangents.IsEmpty() || UVs.IsEmpty() || Indices.IsEmpty()
        || !IndicesAreValid(Indices, VertexCount))
    {
        return false;
    }

    MeshTangents.SetNumUninitialized(VertexCount * 2 * sizeof(uint32));
    uint32* TangentData = reinterpret_cast<uint32*>(MeshTangents.GetData());
    for (int32 Index = 0; Index < VertexCount; ++Index)
    {
        const float BinormalSign = Tangents[Index].W < 0.0f ? -1.0f : 1.0f;
        TangentData[Index * 2] = PackNormal(FVector4f(Tangents[Index].X, Tangents[Index].Y, Tangents[Index].Z, 0.0f));
        TangentData[Index * 2 + 1] = PackNormal(FVector4f(Normals[Index].X, Normals[Index].Y, Normals[Index].Z, BinormalSign));
    }

    CopyView(MeshPositions, Positions);
    CopyView(MeshUVs, UVs);
    MeshIndices = TArray<uint32>(Indices.GetData(), Indices.Num());
    MeshSections = Sections;
    return CreateResources();
}

bool UBngVehicleMeshComponent::UpdateIndices(int32 IndexCount, int64 IndicesAddress)
{
    if (!Resources.IsValid() || IndexCount != MeshIndices.Num())
    {
        return false;
    }

    const TArrayView<const uint32> Indices = MakeCheckedView<uint32>(IndicesAddress, IndexCount);
    if (Indices.IsEmpty() || !IndicesAreValid(Indices, Resources->VertexCount))
    {
        return false;
    }

    FMemory::Memcpy(MeshIndices.GetData(), Indices.GetData(), Indices.Num() * sizeof(uint32));
    UpdateIndexBuffer();
    return true;
}

bool UBngVehicleMeshComponent::BindSkin(int32 NodeCount, int64 SkinVerticesAddress, int32 VertexCount)
{
    if (!Resources.IsValid() || NodeCount <= 0 || NodeCount > MaxSkinNodes || VertexCount != Resources->VertexCount)
    {
        return false;
    }

    const TArrayView<const FBngSkinVertex> SkinView = MakeCheckedView<FBngSkinVertex>(SkinVerticesAddress, VertexCount);
    if (SkinView.IsEmpty() || !SkinVerticesAreValid(SkinView, NodeCount))
    {
        return false;
    }

    CopyView(SkinVertices, SkinView);
    SkinNodeCount = NodeCount;
    BindStoredSkin();
    return true;
}

bool UBngVehicleMeshComponent::SetTake(double Duration, int32 SampleCount, int32 NodeCount,
    int64 TimesAddress, int64 NodesAddress)
{
    if (Duration < 0.0 || SampleCount <= 0 || NodeCount <= 0
        || static_cast<int64>(SampleCount) * NodeCount > MAX_int32 / 3)
    {
        return false;
    }

    const int32 NodeValueCount = SampleCount * NodeCount * 3;
    const TArrayView<const double> Times = MakeCheckedView<double>(TimesAddress, SampleCount);
    const TArrayView<const float> Nodes = MakeCheckedView<float>(NodesAddress, NodeValueCount);
    if (Times.IsEmpty() || Nodes.IsEmpty() || !TimesAreStrictlyIncreasing(Times))
    {
        return false;
    }

    TakeDuration = FMath::Max(Duration, Times[SampleCount - 1]);
    TakeNodeCount = NodeCount;
    TakeTimes = TArray<double>(Times.GetData(), Times.Num());
    TakeNodes = TArray<float>(Nodes.GetData(), Nodes.Num());
    InterpolatedNodes.SetNumUninitialized(NodeCount);

    ExpandBoundsWithNodes(LocalBounds, TakeNodes);
    UpdateBounds();
    MarkRenderTransformDirty();

    SetTime(Time);
    return true;
}

bool UBngVehicleMeshComponent::SetTakeIndices(int32 SampleCount, int32 IndexCount,
    int64 TimesAddress, int64 IndicesAddress)
{
    if (SampleCount <= 0 || IndexCount != MeshIndices.Num()
        || static_cast<int64>(SampleCount) * IndexCount > MAX_int32)
    {
        return false;
    }

    const TArrayView<const double> Times = MakeCheckedView<double>(TimesAddress, SampleCount);
    const TArrayView<const uint32> Indices = MakeCheckedView<uint32>(IndicesAddress, SampleCount * IndexCount);
    if (Times.IsEmpty() || Indices.IsEmpty() || !TimesAreStrictlyIncreasing(Times))
    {
        return false;
    }

    TakeIndexTimes = TArray<double>(Times.GetData(), Times.Num());
    TakeIndices = TArray<uint32>(Indices.GetData(), Indices.Num());
    TakeIndexSample = -1;
    SetTime(Time);
    return true;
}

void UBngVehicleMeshComponent::SetTime(double InTime)
{
    Time = FMath::Clamp(InTime, 0.0, TakeDuration);
    if (!TakeIndexTimes.IsEmpty())
    {
        const int32 Sample = FMath::Clamp(Algo::UpperBound(TakeIndexTimes, Time) - 1, 0, TakeIndexTimes.Num() - 1);
        if (Sample != TakeIndexSample)
        {
            TakeIndexSample = Sample;
            const int32 IndexCount = MeshIndices.Num();
            FMemory::Memcpy(
                MeshIndices.GetData(),
                TakeIndices.GetData() + Sample * IndexCount,
                IndexCount * sizeof(uint32));
            UpdateIndexBuffer();
        }
    }
    if (TakeTimes.IsEmpty())
    {
        return;
    }

    const int32 First = FMath::Clamp(Algo::UpperBound(TakeTimes, Time) - 1, 0, TakeTimes.Num() - 1);
    const int32 Second = FMath::Min(First + 1, TakeTimes.Num() - 1);
    const double Interval = TakeTimes[Second] - TakeTimes[First];
    const float Alpha = Interval > 0.0
        ? FMath::Clamp(static_cast<float>((Time - TakeTimes[First]) / Interval), 0.0f, 1.0f)
        : 0.0f;

    const float* FirstNodes = TakeNodes.GetData() + First * TakeNodeCount * 3;
    if (Alpha == 0.0f)
    {
        UpdateMesh(reinterpret_cast<int64>(FirstNodes), TakeNodeCount);
        return;
    }

    InterpolatedNodes.SetNumUninitialized(TakeNodeCount);
    const float* SecondNodes = TakeNodes.GetData() + Second * TakeNodeCount * 3;
    for (int32 Index = 0; Index < TakeNodeCount; ++Index)
    {
        InterpolatedNodes[Index] = FMath::Lerp(
            FVector3f(FirstNodes[Index * 3], FirstNodes[Index * 3 + 1], FirstNodes[Index * 3 + 2]),
            FVector3f(SecondNodes[Index * 3], SecondNodes[Index * 3 + 1], SecondNodes[Index * 3 + 2]),
            Alpha);
    }

    UpdateMesh(reinterpret_cast<int64>(InterpolatedNodes.GetData()), TakeNodeCount);
}

bool UBngVehicleMeshComponent::UpdateMesh(int64 NodesAddress, int32 NodeCount)
{
    if (!Resources.IsValid() || SkinNodeCount <= 0 || NodeCount != SkinNodeCount)
    {
        return false;
    }

    const TArrayView<const FVector3f> Nodes = MakeCheckedView<FVector3f>(NodesAddress, NodeCount);
    if (Nodes.IsEmpty())
    {
        return false;
    }

    ENQUEUE_RENDER_COMMAND(BngLinkUpdateVehicleMesh)(
        [Resources = Resources, Copy = TArray<FVector3f>(Nodes.GetData(), Nodes.Num())](FRHICommandListImmediate& RHICmdList)
        {
            Resources->Skin_RenderThread(RHICmdList, Copy);
        });
    return true;
}

FPrimitiveSceneProxy* UBngVehicleMeshComponent::CreateSceneProxy()
{
    return Resources.IsValid() ? new FBngVehicleMeshSceneProxy(this, Resources) : nullptr;
}

FBoxSphereBounds UBngVehicleMeshComponent::CalcBounds(const FTransform& LocalToWorld) const
{
    if (!LocalBounds.IsValid)
    {
        return FBoxSphereBounds(LocalToWorld.GetLocation(), FVector::ZeroVector, 0.0);
    }
    return FBoxSphereBounds(LocalBounds).TransformBy(LocalToWorld);
}

int32 UBngVehicleMeshComponent::GetNumMaterials() const
{
    return MeshSections.Num();
}

void UBngVehicleMeshComponent::OnRegister()
{
    Super::OnRegister();
    if (!Resources.IsValid() && CreateResources())
    {
        SetTime(Time);
    }
}

void UBngVehicleMeshComponent::BeginDestroy()
{
    Resources.Reset();
    Super::BeginDestroy();
}

bool UBngVehicleMeshComponent::CreateResources()
{
    if (MeshPositions.IsEmpty() || MeshPositions.Num() % sizeof(FVector3f) != 0
        || MeshTangents.Num() % sizeof(uint32) != 0 || MeshUVs.Num() % sizeof(FVector4f) != 0
        || MeshIndices.IsEmpty() || MeshSections.IsEmpty())
    {
        return false;
    }

    const int32 VertexCount = MeshPositions.Num() / sizeof(FVector3f);
    if (MeshTangents.Num() != VertexCount * 2 * static_cast<int32>(sizeof(uint32))
        || MeshUVs.Num() != VertexCount * static_cast<int32>(sizeof(FVector4f)))
    {
        return false;
    }

    Resources.Reset();
    const ERHIFeatureLevel::Type FeatureLevel = GetScene() ? GetScene()->GetFeatureLevel() : GMaxRHIFeatureLevel;
    Resources = MakeShareable(
        new FBngVehicleMeshResources(FeatureLevel, VertexCount,
            TArray<uint8>(MeshPositions), TArray<uint8>(MeshTangents), TArray<uint8>(MeshUVs),
            TArray<uint32>(MeshIndices), MeshSections),
        [](FBngVehicleMeshResources* Value) { DeleteResourcesOnRenderThread(Value); });

    LocalBounds = PaddedBounds(reinterpret_cast<const FVector3f*>(MeshPositions.GetData()), VertexCount);
    ExpandBoundsWithNodes(LocalBounds, TakeNodes);
    BindStoredSkin();
    UpdateBounds();
    MarkRenderStateDirty();
    return true;
}

void UBngVehicleMeshComponent::BindStoredSkin()
{
    if (!Resources.IsValid() || SkinNodeCount <= 0
        || SkinVertices.Num() != Resources->VertexCount * sizeof(FBngSkinVertex))
    {
        return;
    }

    TArray<FBngSkinVertex> Copy = TypedCopy<FBngSkinVertex>(SkinVertices);
    ENQUEUE_RENDER_COMMAND(BngLinkBindVehicleSkin)(
        [Resources = Resources, Copy = MoveTemp(Copy), NodeCount = SkinNodeCount](FRHICommandListImmediate& RHICmdList) mutable
        {
            Resources->BindSkin_RenderThread(RHICmdList, MoveTemp(Copy), NodeCount);
        });
}

void UBngVehicleMeshComponent::UpdateIndexBuffer()
{
    if (!Resources.IsValid())
    {
        return;
    }

    ENQUEUE_RENDER_COMMAND(BngLinkUpdateVehicleIndices)(
        [Resources = Resources, Indices = TArray<uint32>(MeshIndices)](FRHICommandListImmediate& RHICmdList)
        {
            Resources->UpdateIndices_RenderThread(RHICmdList, Indices);
        });
}

